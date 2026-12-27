import type { Metadata } from "next";
import { KeysCard } from "../components/keys-card";
import { ProblemPanel } from "../components/problem";
import { Card } from "../components/ui/card";
import { apiGet } from "../lib/api";
import { parseTenantSettings } from "../lib/guards";
import { API_WITHOUT_SETTINGS, readSettings, type Setting } from "../lib/settings";

export const metadata: Metadata = { title: "Settings" };

export default async function SettingsPage() {
  const settings = await apiGet("/api/v1/tenant/settings", {}, parseTenantSettings);

  return (
    <>
      <h1>Settings</h1>
      <p className="muted" data-testid="settings-who">
        What the operator of BrowserFleet has set for this tenant. Only the operator can change it, with the command line.
      </p>
      <div className="stack">
        {settings.ok ? (
          readSettings(settings.data).map((setting) => <OneSetting key={setting.id} setting={setting} />)
        ) : settings.problem.kind === "not_found" ? (
          // The route takes no id, so the address itself is what this API does not know.
          <Card>
            <p data-testid="settings-too-old">{API_WITHOUT_SETTINGS}</p>
          </Card>
        ) : (
          <ProblemPanel problem={settings.problem} />
        )}
        <JobHistory />
        <KeysCard />
      </div>
    </>
  );
}

function OneSetting({ setting: { id, title, value, why, about, command } }: Readonly<{ setting: Setting }>) {
  return (
    <Card>
      <h2>{title}</h2>
      <p className="told" data-testid={`setting-${id}`}>
        {value}
      </p>
      <p data-testid={`setting-${id}-why`}>{why}</p>
      <p className="note">{about}</p>
      <p className="note">
        The operator changes this with <code>{command}</code>.
      </p>
    </Card>
  );
}

/** The scheduler alone knows this period, so no value is shown: the API's own copy could be wrong. */
function JobHistory() {
  return (
    <Card>
      <h2>How long old jobs are kept</h2>
      <p data-testid="setting-history">
        This is set for the whole installation, not for each tenant. The dashboard cannot read the value: ask the operator.
      </p>
      <p className="note">When an old job is deleted, its log goes with it, even if files are kept longer.</p>
    </Card>
  );
}
