import type { Metadata } from "next";
import { cookies } from "next/headers";
import { notFound } from "next/navigation";
import { connection } from "next/server";
import type { ReactNode } from "react";
import { ProblemPanel } from "../components/problem";
import { Button } from "../components/ui/button";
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

/** The form at the right; at the left only a drawing of browser windows. */
function Frame({ children }: Readonly<{ children: ReactNode }>) {
  return (
    <div className="login">
      <div className="login-art" aria-hidden="true">
        <div className="login-window login-back" />
        <div className="login-window login-middle" />
        <div className="login-window login-front">
          <i className="login-bar" />
          <i className="login-line" />
          <i className="login-line login-short" />
          <i className="login-field" />
          <i className="login-field" />
          <i className="login-button" />
        </div>
      </div>
      <div className="login-panel">
        <div className="login-form">
          <h1>Log in</h1>
          {children}
        </div>
      </div>
    </div>
  );
}

function NotSetUp({ problem }: Readonly<{ problem: Problem }>) {
  return (
    <Frame>
      <ProblemPanel problem={problem} />
    </Frame>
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
    <Frame>
      {isLoginProblem(problem) ? (
        <div className="login-problem" role="alert">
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
        <p className="login-notice" role="status" data-testid="login-notice">
          {LOGIN_NOTICES[notice]}
        </p>
      ) : null}
      <form method="post" action={action}>
        <Button type="submit" kind="main" className="min-h-12 w-full text-base">
          Log in with your organisation
        </Button>
      </form>
      <p className="muted">
        You sign in at your organisation&apos;s identity provider and then come back here. BrowserFleet never sees your
        password.
      </p>
    </Frame>
  );
}
