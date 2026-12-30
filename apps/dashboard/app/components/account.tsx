import { loginMode } from "../lib/hosts";
import { currentPerson } from "../lib/session";
import { Button } from "./ui/button";

const MENU = "account-menu";

/**
 * Who is logged in, the tenant, the person's other tenants and the way out. Nothing when login is off: it returns
 * before it reads the request, so pages that need no request can still be built ahead. The menu is the browser's own
 * `popover`: a click elsewhere or Escape closes it, and it needs no script of ours.
 */
export async function Account() {
  const mode = loginMode(process.env);
  if (mode.kind !== "oidc") return null;
  const person = await currentPerson(mode);
  if (person === "none") return null;
  const logOut = (
    <form method="post" action="/auth/logout">
      <Button type="submit" className="w-full">
        Log out
      </Button>
    </form>
  );
  if (person === "unknown") return <span className="account">{logOut}</span>;
  return (
    <span className="account">
      <button type="button" className="account-open" popoverTarget={MENU}>
        <span className="who">
          <span className="name" title={person.name} data-testid="account-name">
            {person.name}
          </span>
          <span className="name" title={`${person.tenant}, ${person.role}`} data-testid="account-tenant">
            {`${person.tenant}, ${person.role}`}
          </span>
        </span>
        <svg width="10" height="6" viewBox="0 0 10 6" aria-hidden="true">
          <path className="account-arrow" d="M1 1l4 4 4-4" />
        </svg>
        <span className="visually-hidden">Account menu</span>
      </button>
      <div id={MENU} className="account-menu" popover="auto">
        {/* The whole names: the button cuts long ones off. */}
        <p className="account-full">
          <b>{person.name}</b>
          <span className="muted">{`${person.tenant}, ${person.role}`}</span>
        </p>
        {person.others.length > 0 ? (
          <div className="account-tenants">
            <p className="eyebrow">Switch tenant</p>
            {person.others.map(({ slug, name }) => (
              <form key={slug} method="post" action={`/auth/start?${new URLSearchParams({ tenant: slug })}`}>
                <button type="submit" className="account-tenant">
                  {name}
                </button>
              </form>
            ))}
            <p className="note">You log in once more for it.</p>
          </div>
        ) : null}
        {logOut}
      </div>
    </span>
  );
}
