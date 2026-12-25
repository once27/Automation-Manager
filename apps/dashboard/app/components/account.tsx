import { loginMode } from "../lib/hosts";
import { currentPerson } from "../lib/session";
import { Button } from "./ui/button";
import { Card } from "./ui/card";

/**
 * Who is logged in, the tenant, the person's other tenants and the way out. Nothing when login is off: it returns
 * before it reads the request, so pages that need no request can still be built ahead.
 */
export async function Account() {
  const mode = loginMode(process.env);
  if (mode.kind !== "oidc") return null;
  const person = await currentPerson(mode);
  if (person === "none") return null;
  return (
    <span className="account">
      {person === "unknown" ? null : (
        <>
          <span className="who">
            <span className="name" title={person.name} data-testid="account-name">
              {person.name}
            </span>
            <span className="name" title={`${person.tenant}, ${person.role}`} data-testid="account-tenant">
              {`${person.tenant}, ${person.role}`}
            </span>
          </span>
          {person.others.length > 0 ? (
            <details>
              <summary>Switch tenant</summary>
              <Card as="div" className="tenants p-2">
                {person.others.map(({ slug, name }) => (
                  <form key={slug} method="post" action={`/auth/start?${new URLSearchParams({ tenant: slug })}`}>
                    <Button type="submit" className="name w-full">
                      {name}
                    </Button>
                  </form>
                ))}
              </Card>
            </details>
          ) : null}
        </>
      )}
      <form method="post" action="/auth/logout">
        <Button type="submit">Log out</Button>
      </form>
    </span>
  );
}
