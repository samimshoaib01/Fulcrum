import { useEffect, useId, useRef, useState } from "react";
import { count, label } from "./routingTypes";
import { outcomes, type TrafficBucket, type TrafficHistory } from "./overviewTypes";

const volume = (bucket: TrafficBucket) => outcomes.reduce((sum, outcome) => sum + bucket[outcome], 0);
const timeLabel = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit", hour12: false, timeZone: "UTC" });
const dateLabel = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", timeZone: "UTC" });

export function TrafficChart({ traffic }: { traffic: TrafficHistory }) {
  const frame = useRef<HTMLDivElement>(null);
  const caption = useId();
  const [width, setWidth] = useState(640);
  useEffect(() => {
    if (!frame.current) return;
    const observer = new ResizeObserver(([size]) => setWidth(Math.max(240, Math.floor(size.contentRect.width))));
    observer.observe(frame.current);
    return () => observer.disconnect();
  }, []);

  const height = 218;
  const top = 12;
  const bottom = 185;
  const left = 43;
  const right = width - 12;
  const peak = Math.max(0, ...traffic.buckets.map(volume));
  const step = Math.max(1, Math.ceil(peak / 4));
  const max = step * 4;
  const y = (value: number) => bottom - (bottom - top) * value / max;
  const slot = (right - left) / traffic.buckets.length;
  const barWidth = Math.min(slot * 0.66, 34);
  const x = (index: number) => left + slot * (index + 0.5);
  const tickStride = Math.ceil(traffic.buckets.length / (width < 460 ? 4 : 7));
  const format = (bucket: TrafficBucket) => (traffic.range === "7d" ? dateLabel : timeLabel).format(new Date(bucket.starts_at));

  return (
    <figure className="traffic-figure">
      <div className="traffic-legend">
        {outcomes.map((outcome) => <span key={outcome}><i className={`traffic-${outcome}`} />{label(outcome)}</span>)}
      </div>
      <div ref={frame}>
        <svg width="100%" height={height} viewBox={`0 0 ${width} ${height}`} role="img" aria-labelledby={caption}>
          <title id={caption}>Request counts by time and execution outcome</title>
          {[0, step, step * 2, step * 3, max].map((tick) => <g key={tick}>
            <line x1={left} x2={right} y1={y(tick)} y2={y(tick)} className="traffic-gridline" />
            <text x={left - 7} y={y(tick) + 4} textAnchor="end">{count(tick)}</text>
          </g>)}
          {traffic.buckets.map((bucket, index) => {
            let running = 0;
            return <g key={bucket.starts_at}>
              <title>{format(bucket)} UTC · {volume(bucket)} requests · {bucket.completed} completed · {bucket.failed} failed · {bucket.unserved} unserved · {bucket.pending} pending</title>
              {outcomes.map((outcome) => {
                const start = running;
                running += bucket[outcome];
                return <rect key={outcome} className={`traffic-${outcome}`} x={x(index) - barWidth / 2} width={barWidth}
                  y={y(running)} height={y(start) - y(running)} />;
              })}
              {index % tickStride === 0 && <text x={x(index)} y={bottom + 20} textAnchor={index === 0 ? "start" : "middle"}>{format(bucket)}</text>}
            </g>;
          })}
        </svg>
      </div>
      <figcaption>{peak === 0 ? "No requests in this range." :
        `${traffic.bucket_seconds >= 3600 ? traffic.bucket_seconds / 3600 + "h" : traffic.bucket_seconds / 60 + "m"} buckets · UTC · latest bucket still in progress`}</figcaption>
    </figure>
  );
}

export function ModelMix({ traffic }: { traffic: TrafficHistory | null }) {
  if (!traffic) return <p className="overview-empty">Loading model traffic…</p>;
  const total = traffic.served_models.reduce((sum, row) => sum + row.requests, 0);
  if (total === 0) return <p className="overview-empty">No requests served in this range.</p>;
  const models = traffic.served_models.slice(0, 6);
  const remainder = total - models.reduce((sum, row) => sum + row.requests, 0);
  return (
    <ul className="model-mix">
      {models.map((row) => <ModelShare key={row.model_id} name={row.model_id} requests={row.requests} total={total} />)}
      {remainder > 0 && <ModelShare name="Other models" requests={remainder} total={total} />}
    </ul>
  );
}

function ModelShare({ name, requests, total }: { name: string; requests: number; total: number }) {
  return <li>
    <div><span>{name}</span><b>{count(requests)}</b></div>
    <meter min="0" max={total} value={requests} aria-label={`${name} share of served requests`} />
  </li>;
}
