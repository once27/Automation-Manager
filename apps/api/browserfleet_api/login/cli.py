"""Admin CLI commands for who may log in to a tenant (ADR-0017).

All of them also work for a suspended tenant: nobody can enter it meanwhile, and its
rules can be put right before it is resumed.
"""

import argparse
from collections.abc import Callable
from uuid import UUID

from browserfleet_api.api_keys.cli import key_line, tenant_transaction, time_text
from browserfleet_api.api_keys.service import active_keys_made_by
from browserfleet_api.audit.log import cli_actor
from browserfleet_api.db.models import AccessRule, User
from browserfleet_api.login.access import (
    RuleKind,
    add_rule,
    check_rule_value,
    list_rules,
    list_users,
    remove_rule,
    set_user_enabled,
)
from browserfleet_api.scopes import ROLE_SCOPES


def _rule_value(kind: RuleKind) -> Callable[[str], str]:
    def parse(value: str) -> str:
        try:
            return check_rule_value(kind, value)
        except ValueError as error:
            raise argparse.ArgumentTypeError(str(error)) from error

    return parse


def add_login_commands(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]",  # pyright: ignore[reportPrivateUsage]
    *,
    tenant_slug: Callable[[str], str],
) -> None:
    """Add the commands; each sets ``run``, which returns the lines to print."""
    add = commands.add_parser(
        "add-access-rule",
        help="let a group of the login provider, or one person, into a tenant",
    )
    add.add_argument("--tenant-slug", required=True, type=tenant_slug)
    who = add.add_mutually_exclusive_group(required=True)
    who.add_argument(
        "--group",
        type=_rule_value("group"),
        help="the group exactly as the provider sends it (it may be an ID)",
    )
    who.add_argument(
        "--subject",
        type=_rule_value("subject"),
        help="one person's fixed ID at the provider (sub), not the email address",
    )
    add.add_argument("--role", required=True, choices=tuple(ROLE_SCOPES))
    add.add_argument(
        "--read-traces",
        action="store_true",
        help=(
            "also let them download Playwright traces, which hold everything the "
            "browser saw and typed, passwords and cookies included; no role does"
        ),
    )
    add.set_defaults(run=_add_access_rule)

    rules = commands.add_parser(
        "list-access-rules", help="show who may log in to a tenant, and as what"
    )
    rules.add_argument("--tenant-slug", required=True, type=tenant_slug)
    rules.set_defaults(run=_list_access_rules)

    remove = commands.add_parser(
        "remove-access-rule",
        help="delete a rule and log everybody out of the tenant",
    )
    remove.add_argument("--tenant-slug", required=True, type=tenant_slug)
    remove.add_argument("--rule-id", required=True, type=UUID)
    remove.set_defaults(run=_remove_access_rule)

    users = commands.add_parser(
        "list-users", help="show the people who have logged in to a tenant"
    )
    users.add_argument("--tenant-slug", required=True, type=tenant_slug)
    users.set_defaults(run=_list_users)

    for name, enabled, text in (
        ("disable-user", False, "log a person out of a tenant and keep them out"),
        ("enable-user", True, "let the access rules decide about a person again"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("--tenant-slug", required=True, type=tenant_slug)
        command.add_argument("--user-id", required=True, type=UUID)
        command.set_defaults(run=_set_user_enabled, enabled=enabled)


def _add_access_rule(args: argparse.Namespace) -> str:
    kind: RuleKind = "subject" if args.group is None else "group"
    with tenant_transaction(args.tenant_slug, active_only=False) as (session, tenant):
        rule, added = add_rule(
            session,
            cli_actor(),
            tenant_id=tenant,
            kind=kind,
            value=args.subject if args.group is None else args.group,
            role=args.role,
            read_traces=args.read_traces,
        )
        rule_id = rule.id
    if not added:
        return f"Access rule {rule_id} already says this; nothing changed"
    return f"Access rule {rule_id} added; it counts from the next login"


def _list_access_rules(args: argparse.Namespace) -> str:
    with tenant_transaction(args.tenant_slug, active_only=False) as (session, tenant):
        lines = [_rule_line(rule) for rule in list_rules(session, tenant_id=tenant)]
    return "\n".join(lines) or "no access rules: nobody can log in to this tenant"


def _remove_access_rule(args: argparse.Namespace) -> str:
    with tenant_transaction(args.tenant_slug, active_only=False) as (session, tenant):
        ended = remove_rule(
            session, cli_actor(), tenant_id=tenant, rule_id=args.rule_id
        )
    return (
        f"Access rule {args.rule_id} removed\n"
        f"Sessions ended: {ended} (everybody in this tenant; who still has a rule "
        "logs in again)"
    )


def _list_users(args: argparse.Namespace) -> str:
    with tenant_transaction(args.tenant_slug, active_only=False) as (session, tenant):
        lines = [_user_line(user) for user in list_users(session, tenant_id=tenant)]
    return "\n".join(lines) or "nobody has logged in to this tenant"


def _set_user_enabled(args: argparse.Namespace) -> str:
    with tenant_transaction(args.tenant_slug, active_only=False) as (session, tenant):
        changed, ended = set_user_enabled(
            session,
            cli_actor(),
            tenant_id=tenant,
            user_id=args.user_id,
            enabled=args.enabled,
        )
        # After the wait for the person's row: a key they were just making is there.
        made = active_keys_made_by(session, tenant_id=tenant, user_id=args.user_id)
        keys = [f"  {key_line(key)}" for key in made]
    word = "enabled" if args.enabled else "disabled"
    first = f"User {args.user_id} {word if changed else f'was already {word}'}"
    if args.enabled:
        return first
    lines = [first, f"Sessions ended: {ended} (in this tenant only)"]
    if keys:
        lines += [
            f"API keys this person made in this tenant that still work: {len(keys)}",
            *keys,
            "They were not revoked, because programs may use them. To end one:",
            f"  revoke-api-key --tenant-slug {args.tenant_slug} --key-id <ID>",
        ]
    else:
        lines.append("API keys this person made in this tenant that still work: none")
    return "\n".join(lines)


def _shown(value: str | None) -> str:
    # Any console can write it, and it cannot steer the terminal.
    return "-" if value is None else value.encode("unicode_escape").decode("ascii")


def _role(of: AccessRule | User) -> str:
    return f"{of.role} with traces" if of.read_traces else of.role


def _rule_line(rule: AccessRule) -> str:
    return (
        f"{rule.id}  {_role(rule)}  created {time_text(rule.created_at)}  "
        f"{rule.kind} {_shown(rule.value)}"
    )


def _user_line(user: User) -> str:
    return (
        f"{user.id}  {user.status}  {_role(user)}  "
        f"last login {time_text(user.last_login_at)}  "
        f"subject {_shown(user.oidc_subject)}  email {_shown(user.email)}"
    )
