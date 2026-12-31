import type { Metadata } from "next";
import Link from "next/link";
import { KeyActions, KeyAnswers } from "../../components/key-answers";
import { KeyForm } from "../../components/key-form";
import { KEYS_NEED_LOGIN } from "../../components/keys-card";
import { PageHead } from "../../components/page-head";
import { ProblemPanel } from "../../components/problem";
import { StateWord } from "../../components/state-word";
import { Value } from "../../components/value";
import { apiGet, type ApiResult } from "../../lib/api";
import { currentTimeMs, formatUtc, isUuid, label, relative, secondsSince, whole } from "../../lib/format";
import { parseKeyPage } from "../../lib/guards";
import { givable, keyRevoking, keyState, orderKeys, scopeWords } from "../../lib/key-form";
import { reader } from "../../lib/session";
import type { ApiKeyRow } from "../../lib/types";

export const metadata: Metadata = { title: "API keys" };

const LIMIT = 1000;
const MAX_PAGES = 10;
const SHOWN = 200;

type Keys = { items: ApiKeyRow[]; cut: boolean };

/** All keys: the API lists the oldest first, and the one that matters after a lost answer is the newest. */
async function getKeys(): Promise<ApiResult<Keys>> {
  const items: ApiKeyRow[] = [];
  for (let page = 0; page < MAX_PAGES; page += 1) {
    const found = await apiGet("/api/v1/api-keys", { limit: LIMIT, offset: page === 0 ? undefined : page * LIMIT }, parseKeyPage);
    if (!found.ok) return found;
    items.push(...found.data.items);
    if (found.data.items.length < LIMIT) return { ok: true, data: { items, cut: false } };
  }
  return { ok: true, data: { items, cut: true } };
}

export default async function KeysPage() {
  const { mode, person } = await reader();
  const held = person?.scopes ?? [];
  // Whoever may not read the list is told so without asking. When it is not known who it is, the API says why.
  const looks = mode.kind === "oidc" && (person === null || held.includes("key:read"));
  const keys = looks ? await getKeys() : null;
  // The form is at the same place in every case, so that a new key that is shown, or what is typed, survives a refresh
  // in which the API does not answer.
  return (
    <>
      <p className="crumbs entry-crumbs">
        <Link href="/settings">Settings</Link> / API keys
      </p>
      <PageHead title="API keys" say="Programs use a key to talk to the BrowserFleet API." />
      {mode.kind === "key" ? (
        <div className="page">
          <p data-testid="keys-need-login">{KEYS_NEED_LOGIN}</p>
        </div>
      ) : null}
      {mode.kind === "misconfigured" ? (
        <div className="page">
          <ProblemPanel problem={{ kind: "config", message: mode.message }} />
        </div>
      ) : null}
      {mode.kind === "oidc" ? (
        <div className="keys-page">
          <section className="keys-make">
            <h2>Make a key</h2>
            <p className="muted">
              A key belongs to the tenant: it goes on working when you log out, and also when you lose your access, until it
              ends or somebody revokes it.
            </p>
            <KeyForm may={held.includes("key:write")} offered={givable(held)} />
            {person !== null && !held.includes("key:write") ? (
              <p data-testid="look-only">{`Only administrators make and revoke keys. Your role is ${person.role}.`}</p>
            ) : null}
          </section>
          <section className="keys-list">
            <KeyAnswers>
              {keys === null ? null : keys.ok ? <KeyList keys={keys.data} held={person === null ? null : held} /> : <ProblemPanel problem={keys.problem} />}
            </KeyAnswers>
          </section>
        </div>
      ) : null}
    </>
  );
}

/** `held` is null while it is not known who is logged in. */
function KeyList({ keys: { items, cut }, held }: Readonly<{ keys: Keys; held: string[] | null }>) {
  const now = currentTimeMs();
  const ordered = orderKeys(items);
  return (
    <>
      <h2>{`Keys of this tenant (${whole(items.length)}${cut ? "+" : ""})`}</h2>
      {cut || ordered.length > SHOWN ? (
        <p className="note" data-testid="keys-cut">
          {cut
            ? "There are more keys than this page reads, and the newest may be missing. The command list-api-keys shows them all."
            : `The first ${SHOWN} are shown: those that work, then those that ended, the newest first. The command list-api-keys shows them all.`}
        </p>
      ) : null}
      {items.length === 0 ? (
        <p>There are no keys.</p>
      ) : (
        <ul className="keys">
          {ordered.slice(0, SHOWN).map((key) => (
            <OneKey key={key.id} row={key} held={held} now={now} />
          ))}
        </ul>
      )}
    </>
  );
}

function OneKey({ row, held, now }: Readonly<{ row: ApiKeyRow; held: string[] | null; now: number }>) {
  const revoking = isUuid(row.id) && held !== null ? keyRevoking(row, held) : null;
  const seconds = secondsSince(row.last_used_at, now);
  const used = row.last_used_at === null ? "Never used" : seconds === null ? "Last use not known" : `Last used ${relative(seconds)}`;
  const ends = row.ends_unknown ? "Its end is not known" : row.expires_at === null ? "Has no end" : `End: ${formatUtc(row.expires_at)}`;
  const tone = row.status === "active" ? "success" : row.status === "expired" || row.status === "revoked" ? "neutral" : "unknown";
  return (
    <li className={tone === "neutral" ? "keys-over" : undefined}>
      <div>
        <h3 className="keys-name" data-testid="key-name">
          {label(row.name, row.id)}
        </h3>
        <p>
          <StateWord tone={tone} testid="key-state">
            <Value value={keyState(row.status)} />
          </StateWord>
        </p>
        <p className="note">
          Starts with <code data-testid="key-prefix"><Value value={row.key_prefix} /></code>
        </p>
      </div>
      <div className="keys-can">
        <p data-testid="key-scopes">
          {row.scopes === null
            ? "What it may do could not be read."
            : `May ${row.scopes.length === 0 ? "do nothing" : row.scopes.map(scopeWords).join("; ")}.`}
        </p>
        <p className="note" data-testid="key-times">
          {`Made: ${formatUtc(row.created_at) ?? "not known"}. ${used}. ${ends}.`}
        </p>
        {revoking === "command line" ? (
          <p className="note" data-testid="key-command-line">
            It can do more than your role, or that could not be read. It is for the command line: revoke-api-key ends it.
          </p>
        ) : null}
      </div>
      {/* Also without a button, so that an open question stays. The answer is shown above the list: a revoked key can
          fall behind those shown. Null while the person is not known: that does not mean that the key has changed. */}
      <KeyActions
        id={row.id}
        name={label(row.name, row.id)}
        prefix={row.key_prefix}
        offers={held === null ? null : revoking !== null && revoking !== "command line" ? [revoking.offer] : []}
      />
    </li>
  );
}
