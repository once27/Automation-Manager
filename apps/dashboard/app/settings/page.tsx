import type { Metadata } from "next";
import { KeysCard } from "../components/keys-card";
import { PageHead } from "../components/page-head";
import { ProblemPanel } from "../components/problem";
import { apiGet } from "../lib/api";
import { parseTenantSettings } from "../lib/guards";
import { scopeWords } from "../lib/key-form";
import { reader } from "../lib/session";
import { API_WITHOUT_SETTINGS, readSettings, type Setting } from "../lib/settings";

export const metadata: Metadata = { title: "Settings" };

export default async function SettingsPage() {
  const settings = await apiGet("/api/v1/tenant/settings", {}, parseTenantSettings);

  return (
    <>
      <PageHead title="Settings" say="For everybody who works in this tenant." />
      <div className="settings-page">
        <section className="settings-group">
          <h2>Limits and storage</h2>
          <p className="muted" data-testid="settings-who">
            What the operator of BrowserFleet has set for this tenant. Only the operator can change it, with the command line.
          </p>
          {settings.ok ? (
            readSettings(settings.data).map((setting) => <OneSetting key={setting.id} setting={setting} />)
          ) : settings.problem.kind === "not_found" ? (
            // The route takes no id, so the address itself is what this API does not know.
            <p className="settings-row" data-testid="settings-too-old">
              {API_WITHOUT_SETTINGS}
            </p>
          ) : (
            <ProblemPanel problem={settings.problem} />
          )}
          <JobHistory />
        </section>
        <div className="settings-side">
          <KeysCard />
          <You />
        </div>
      </div>
    </>
  );
}

function OneSetting({ setting: { id, title, value, why, about, command } }: Readonly<{ setting: Setting }>) {
  return (
    <div className="settings-row">
      <h3>{title}</h3>
      <p className="settings-value" data-testid={`setting-${id}`}>
        {value}
      </p>
      <div className="settings-words">
        <p data-testid={`setting-${id}-why`}>{why}</p>
        <p className="muted">{about}</p>
        <p className="note">
          The operator changes this with <code>{command}</code>.
        </p>
      </div>
    </div>
  );
}

/** The scheduler alone knows this period, so no value is shown: the API's own copy could be wrong. */
function JobHistory() {
  return (
    <div className="settings-row">
      <h3>How long old jobs are kept</h3>
      <p className="settings-value settings-unknown">Not shown here</p>
      <div className="settings-words">
        <p data-testid="setting-history">
          This is set for the whole installation, not for each tenant. The dashboard cannot read the value: ask the operator.
        </p>
        <p className="muted">When an old job is deleted, its log goes with it, even if files are kept longer.</p>
      </div>
    </div>
  );
}

/** What the person who is logged in may do, as the API says it. Nothing without login. */
async function You() {
  const { person } = await reader();
  if (person === null) return null;
  return (
    <section className="settings-group" data-testid="settings-you">
      <h2>You</h2>
      <p>
        <b>{person.name}</b>
        {` is logged in to ${person.tenant} with the role `}
        <b>{person.role}</b>. With it you can:
      </p>
      <ul className="settings-rights">
        {person.scopes.map((scope) => (
          <li key={scope}>{scopeWords(scope)}</li>
        ))}
      </ul>
      <p className="note">Your role comes from the access rules that the operator of BrowserFleet has set. The API checks it at every request.</p>
    </section>
  );
}
