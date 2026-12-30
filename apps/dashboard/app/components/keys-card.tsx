import Link from "next/link";
import { reader } from "../lib/session";
import { buttonVariants } from "./ui/button";

/** On a dashboard with one key for everybody. It says nothing about keys that nobody asked the API about. */
export const KEYS_NEED_LOGIN = "API keys are shown here only to administrators who log in, and this dashboard has no login.";

/** The way from the Settings page to the API keys. It asks the API nothing about them. */
export async function KeysCard() {
  const { mode, person } = await reader();
  if (mode.kind === "misconfigured") return null; // the page has said so
  return (
    <section className="settings-group">
      <h2>API keys</h2>
      {mode.kind === "key" ? (
        <p data-testid="setting-keys">{KEYS_NEED_LOGIN}</p>
      ) : person === null ? (
        <p data-testid="setting-keys">It is not known who is logged in, so it is not known whether you may see them.</p>
      ) : person.scopes.includes("key:read") ? (
        <>
          <p data-testid="setting-keys">
            Programs use a key to talk to the BrowserFleet API. See which keys there are, what each may do and when it was last
            used, make a new one, or revoke one.
          </p>
          <Link className={buttonVariants({ kind: "main" })} href="/settings/keys">
            Open the API keys
          </Link>
        </>
      ) : (
        <p data-testid="setting-keys">{`Only administrators see them. Your role is ${person.role}.`}</p>
      )}
    </section>
  );
}
