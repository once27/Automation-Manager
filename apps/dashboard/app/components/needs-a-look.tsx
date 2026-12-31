import Link from "next/link";
import { asideKey } from "../lib/aside";
import { FIRST_LOOKS, MOST_LOOKS, leftOut, overviewPath, type Look, type Window } from "../lib/overview";
import type { Span } from "../lib/timeline";
import { cn } from "../lib/utils";
import { Pin, type PinMark } from "./pin";
import { buttonVariants } from "./ui/button";

type Choices = { ended: Window; span: Span };

function Kept({ ended, span }: Choices) {
  return (
    <>
      <input type="hidden" name="ended" value={ended} />
      <input type="hidden" name="span" value={span} />
    </>
  );
}

/**
 * What needs somebody, each with one thing to do. The cross hides an entry in this browser only: a plain form, so that it
 * works without JavaScript. `pins` has one mark for each of the `looks`. `sure` is false when there may be more.
 */
export function NeedsYou({
  looks,
  pins,
  all,
  sure,
  choices,
}: Readonly<{ looks: Look[]; pins: PinMark[]; all: boolean; sure: boolean; choices: Choices }>) {
  const shown = looks.slice(0, all ? MOST_LOOKS : FIRST_LOOKS);
  const rest = looks.slice(shown.length);
  // The page that shows all of them, or, when it is that one, the pages that have what is left.
  const more =
    rest.length === 0
      ? []
      : all
        ? leftOut(rest)
        : [{ href: overviewPath({ ...choices, all: true }), text: `${rest.length.toLocaleString("en-US")} more` }];
  return (
    <section aria-label="Needs you">
      <ul className={cn("ov-needs", all && "all", shown.length === 1 && "solo")}>
        {shown.map((look, index) => {
          const { what, detail, href, action, kind, trouble, back } = look;
          const pin = pins[index];
          const key = asideKey(trouble);
          return (
            <li key={`${trouble.kind} ${trouble.id}`} className={cn("ov-need", pin.top && "ov-lead", kind === "failures" ? "aim-bad" : pin.n <= FIRST_LOOKS && `aim-${pin.n}`)}>
              <div className="ov-need-in">
                <Pin mark={pin} />
                <div className="ov-need-text">
                  <b data-testid="look">{what}</b>
                  {detail === null ? null : <span>{detail}</span>}
                </div>
                <Link className={cn(buttonVariants(), pin.top && "bg-on-danger text-danger")} href={href} prefetch={false}>
                  {action}
                </Link>
                {key === null ? null : (
                  <form action="/actions/aside" method="post">
                    <input type="hidden" name="key" value={key} />
                    <Kept {...choices} />
                    <button className="ov-cross" aria-label={`Set aside: ${what}`} title={`Set aside: hide this in this browser. ${back}`}>
                      <svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true">
                        <path d="M2 2l8 8M10 2l-8 8" />
                      </svg>
                    </button>
                  </form>
                )}
              </div>
            </li>
          );
        })}
        {more.map(({ href, text }) => (
          <li key={href} className="ov-need more">
            <Link href={href} prefetch={false} data-testid="looks-more">
              {`and ${sure ? "" : "at least "}${text}`}
            </Link>
          </li>
        ))}
      </ul>
      {all && looks.length > FIRST_LOOKS ? (
        <p className="ov-less">
          <Link href={overviewPath(choices)} prefetch={false}>{`Show only the first ${FIRST_LOOKS}`}</Link>
        </p>
      ) : null}
    </section>
  );
}

/** Says what setting aside means: nothing is solved by it. */
export function AsideNote() {
  return (
    <p className="ov-aside-note" data-testid="aside-note">
      What is set aside is hidden in this browser only and may still need somebody. A quiet worker, a saved login or a fleet with no
      worker online comes back when it happens once more; anything else at the next full hour (UTC), or earlier when there are clearly more jobs.
    </p>
  );
}

/** Says how many entries are set aside, and brings them back. */
export function SetAside({ count, choices }: Readonly<{ count: number; choices: Choices }>) {
  return (
    <form className="ov-aside" action="/actions/aside" method="post">
      <input type="hidden" name="back" value="all" />
      <Kept {...choices} />
      <button data-testid="set-aside">{`Show ${count} set aside`}</button>
    </form>
  );
}
