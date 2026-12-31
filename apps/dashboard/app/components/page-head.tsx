import type { ReactNode } from "react";

/** The top of a page: its name, one sentence beside it, and what can be done at the right (`children`). */
export function PageHead({ title, say, children }: Readonly<{ title: ReactNode; say?: ReactNode; children?: ReactNode }>) {
  return (
    <div className="page-head">
      <h1>{title}</h1>
      {say ? <p className="say">{say}</p> : null}
      {children ? <div className="end">{children}</div> : null}
    </div>
  );
}
