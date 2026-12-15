import type { ReactNode } from "react";

/**
 * A captioned table in a scrollable region. The region is focusable so that a keyboard user can scroll a
 * table that is wider than the screen.
 */
export function DataTable({
  caption,
  columns,
  children,
}: Readonly<{ caption: string; columns: string[]; children: ReactNode }>) {
  return (
    <div className="table-wrap" role="region" aria-label={caption} tabIndex={0}>
      <table>
        <caption>{caption}</caption>
        <thead>
          <tr>
            {columns.map((column) => (
              <th key={column} scope="col">
                {column}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>{children}</tbody>
      </table>
    </div>
  );
}
