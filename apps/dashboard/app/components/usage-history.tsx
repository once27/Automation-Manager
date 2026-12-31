import type { ApiResult } from "../lib/api";
import { formatDuration } from "../lib/format";
import type { UsageHistory } from "../lib/types";
import { CHART_HEIGHT, CHART_WIDTH, usageChart, type UsageChart } from "../lib/usage-chart";
import { ProblemPanel } from "./problem";

const percent = (share: number) => `${Math.round(share * 100)}%`;

/** CPU, memory and jobs held over the last day. A failed request is reported in this part only. */
export function UsageCharts({
  result,
  slots,
}: Readonly<{ result: ApiResult<UsageHistory>; slots: number | null }>) {
  if (!result.ok || result.data.items.length === 0) {
    return (
      <section>
        <h2 className="worker-title">Last 24 hours</h2>
        {result.ok ? (
          <p data-testid="history-empty">No CPU or memory readings in the last 24 hours.</p>
        ) : result.problem.code === "NOT_FOUND" ? (
          // An API that has the route answers WORKER_NOT_FOUND for a worker it does not know.
          <p className="warn" data-testid="history-unsupported">
            This API version does not record a worker&apos;s load. Upgrade the API.
          </p>
        ) : (
          <ProblemPanel problem={result.problem} />
        )}
      </section>
    );
  }

  const history = result.data;
  const minutes = Math.round(history.bucket_seconds / 60);
  const cpu = usageChart(history, (bucket) => ({ average: bucket.cpu_avg, highest: bucket.cpu_max }), 1);
  const memory = usageChart(history, (bucket) => ({ average: bucket.memory_avg, highest: bucket.memory_max }), 1);
  const most = Math.max(0, ...history.items.map((bucket) => bucket.active_jobs_max ?? 0));
  const top = Math.max(1, slots ?? 0, most);
  const held = usageChart(
    history,
    (bucket) => ({ average: bucket.active_jobs_max, highest: bucket.active_jobs_max }),
    top,
  );
  const shares = ({ numbers }: UsageChart) =>
    numbers && `Average ${percent(numbers.average)}, highest ${percent(numbers.highest)}.`;
  // After the limit was lowered, more jobs may have been held than it allows now.
  const atMost = slots !== null && most <= slots ? `At most ${most} of ${slots} at once.` : `At most ${most} at once.`;

  return (
    <section>
      <div className="chart-head">
        <h2 className="worker-title">Last 24 hours</h2>
        <span className="chart-key">
          <span>
            <i className="key-average" aria-hidden="true" />
            {`average of ${minutes} minutes`}
          </span>
          <span>
            <i className="key-highest" aria-hidden="true" />
            highest
          </span>
          <span>
            <i className="key-gap" aria-hidden="true" />
            no readings
          </span>
        </span>
      </div>
      <div className="charts">
        <Chart title="CPU" chart={cpu} top="100%" say={shares(cpu)} />
        <Chart title="Memory" chart={memory} top="100%" say={shares(memory)} />
        <Chart
          title="Jobs held"
          chart={held}
          top={String(top)}
          say={held.numbers && `${atMost} The line shows the most in each ${minutes} minutes.`}
        />
        <div className="axis chart-axis">
          <span>24 h ago</span>
          <span>18 h</span>
          <span>12 h</span>
          <span>6 h</span>
          <span>now</span>
        </div>
      </div>
    </section>
  );
}

/** One chart with the sentence that says the same. `say` is null when there is no reading in the whole time. */
function Chart({
  title,
  chart,
  top,
  say,
}: Readonly<{ title: string; chart: UsageChart; top: string; say: string | null }>) {
  const gap = chart.gapSeconds > 0 ? ` No readings for ${formatDuration(chart.gapSeconds)}.` : "";
  const sentence = say === null ? "No readings in the last 24 hours." : `${say}${gap}`;
  return (
    <div className="chart">
      <div>
        <h3>{title}</h3>
        <p className="note" data-testid="chart-says">
          {sentence}
        </p>
      </div>
      <div className="plot">
        <span className="plot-top" aria-hidden="true">
          {top}
        </span>
        <span className="plot-zero" aria-hidden="true">
          0
        </span>
        <svg
          viewBox={`0 0 ${CHART_WIDTH} ${CHART_HEIGHT}`}
          preserveAspectRatio="none"
          role="img"
          aria-label={`${title}, last 24 hours. ${sentence}`}
        >
          {chart.gaps.map(({ x, width }) => (
            <rect key={x} className="chart-gap" x={x} y={0} width={width} height={CHART_HEIGHT} />
          ))}
          {[0, CHART_HEIGHT / 2, CHART_HEIGHT].map((y) => (
            <line key={y} className="chart-grid" x1={0} x2={CHART_WIDTH} y1={y} y2={y} />
          ))}
          <path className="chart-area" d={chart.area} />
          <path className="chart-highest" d={chart.highest} />
          <path className="chart-average" d={chart.average} />
        </svg>
      </div>
    </div>
  );
}
