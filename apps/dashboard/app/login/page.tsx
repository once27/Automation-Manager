import type { Metadata } from "next";
import { cookies } from "next/headers";
import { notFound } from "next/navigation";
import { connection } from "next/server";
import { ProblemPanel } from "../components/problem";
import { Button } from "../components/ui/button";
import { Card } from "../components/ui/card";
import { apiAddress, type Problem } from "../lib/api-call";
import { loginMode } from "../lib/hosts";
import {
  LOGIN_NOTICES,
  LOGIN_PROBLEMS,
  cookieNames,
  isLoginNotice,
  isLoginProblem,
  isRequestId,
  isSubject,
  localPath,
} from "../lib/login";

export const metadata: Metadata = { title: "Log in" };

function NotSetUp({ problem }: Readonly<{ problem: Problem }>) {
  return (
    <>
      <h1>Log in</h1>
      <ProblemPanel problem={problem} />
    </>
  );
}

export default async function LoginPage({ searchParams }: PageProps<"/login">) {
  await connection();
  const mode = loginMode(process.env);
  if (mode.kind === "key") notFound();
  if (mode.kind === "misconfigured") return <NotSetUp problem={{ kind: "config", message: mode.message }} />;
  const address = apiAddress();
  if (!address.ok) return <NotSetUp problem={address.problem} />;

  // Only words this dashboard knows are shown: anybody can make a link to this page.
  const { next, problem, notice, ref } = await searchParams;
  const subject = problem === "refused" ? (await cookies()).get(cookieNames(mode.secure).refused)?.value : undefined;
  const wanted = localPath(next);
  const action = wanted === "/" ? "/auth/start" : `/auth/start?${new URLSearchParams({ next: wanted })}`;
  return (
    <div className="login">
      <Card className="p-8">
        <h1>Log in</h1>
        <p className="muted">
          You sign in at your organisation&apos;s identity provider and then come back here. BrowserFleet never sees your
          password.
        </p>
        {isLoginProblem(problem) ? (
          <div className="problem" role="alert">
            <p data-testid="login-problem">{LOGIN_PROBLEMS[problem]}</p>
            {isSubject(subject) ? (
              <p>
                Your ID at the identity provider, to pass on: <code data-testid="login-subject">{subject}</code>
              </p>
            ) : null}
            {isRequestId(ref) ? <p>Request ID: {ref}</p> : null}
          </div>
        ) : null}
        {isLoginNotice(notice) ? (
          <p role="status" data-testid="login-notice">
            {LOGIN_NOTICES[notice]}
          </p>
        ) : null}
        <form method="post" action={action} className="mt-5">
          <Button type="submit" className="w-full border-accent bg-accent py-2.5 text-sm text-on-accent hover:bg-accent hover:underline">
            Log in with your organisation
          </Button>
        </form>
      </Card>
    </div>
  );
}
