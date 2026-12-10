import { useEffect, useId, useRef, useState } from "react";
import { percent, usd, type ExperimentReport } from "./experimentTypes";

export function ExperimentChart({ report }: { report: ExperimentReport }) {
  const frame = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(640);
  const captionId = useId();

  const points = report.arms.flatMap((row) => {
    if (row.cost_per_1000_usd === null || row.quality === null) return [];
    const arm = report.experiment.arms.find((item) => item.id === row.arm_id);
    return [{ ...row, name: arm?.label ?? row.arm_id, cost: Number(row.cost_per_1000_usd), rate: row.quality }];
  });
  const hasPoints = points.length > 0;

  useEffect(() => {
    if (!frame.current) return;
    const observer = new ResizeObserver(([size]) => setWidth(Math.max(260, size.contentRect.width)));
    observer.observe(frame.current);
    return () => observer.disconnect();
  }, [hasPoints]);

  if (!hasPoints) {
    return <p className="experiment-empty">The chart appears when an arm has priced requests and sampled grades.</p>;
  }

  const left = 55;
  const right = width - 22;
  const top = 20;
  const bottom = 202;
  const maxCost = Math.max(...points.map((point) => point.cost));
  const costEnd = maxCost > 0 ? maxCost * 1.12 : 1;
  const x = (cost: number) => left + cost * (right - left) / costEnd;
  const y = (rate: number) => bottom - rate * (bottom - top);
  const frontier = report.frontier_arm_ids.flatMap((id) => points.filter((point) => point.arm_id === id));
  const tickCount = width < 430 ? 3 : 5;
  const costTicks = maxCost === 0 ? [0] : Array.from({ length: tickCount }, (_, index) => maxCost * index / (tickCount - 1));

  return (
    <figure className="experiment-figure">
      <div ref={frame}>
        <svg width="100%" height="258" viewBox={`0 0 ${width} 258`} role="img" aria-labelledby={captionId}>
          <text x={(left + right) / 2} y="250" textAnchor="middle">Cost per 1,000 finalized requests (USD)</text>
          <text transform={`translate(12 ${(top + bottom) / 2}) rotate(-90)`} textAnchor="middle">Quality pass rate</text>
          {[0, 0.25, 0.5, 0.75, 1].map((rate) => (
            <g key={rate} className="experiment-gridline">
              <line x1={left} x2={right} y1={y(rate)} y2={y(rate)} />
              <text x={left - 8} y={y(rate) + 4} textAnchor="end">{percent(rate)}</text>
            </g>
          ))}
          {costTicks.map((cost) => (
            <text key={cost} x={x(cost)} y={bottom + 20} textAnchor="middle">{usd(cost)}</text>
          ))}
          {frontier.length > 1 && (
            <polyline className="experiment-frontier" points={frontier.map((point) => `${x(point.cost)},${y(point.rate)}`).join(" ")} />
          )}
          {points.map((point) => (
            <g key={point.arm_id} className={point.frontier === "efficient" ? "experiment-point efficient" : "experiment-point"}>
              <title>{point.name} · {usd(point.cost)} per 1,000 · {percent(point.rate)} pass · {point.frontier}</title>
              {point.quality_interval_95 && <line x1={x(point.cost)} x2={x(point.cost)}
                y1={y(point.quality_interval_95[0])} y2={y(point.quality_interval_95[1])} />}
              {point.frontier === "efficient"
                ? <circle cx={x(point.cost)} cy={y(point.rate)} r="6" />
                : point.frontier === "latency_excluded"
                  ? <path fill="none" d={`M ${x(point.cost) - 5} ${y(point.rate) - 5} l 10 10 m -10 0 l 10 -10`} />
                  : <rect x={x(point.cost) - 5} y={y(point.rate) - 5} width="10" height="10" />}
            </g>
          ))}
        </svg>
      </div>
      <figcaption id={captionId}>Circles show the Pareto frontier. Squares show dominated strategies. Crosses fall outside the latency limit. Vertical bars show approximate 95% quality intervals.</figcaption>
    </figure>
  );
}
