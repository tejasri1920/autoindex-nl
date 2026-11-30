"""Stage 3 - Execution profiling.

Runs the query with EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) and pulls out the numbers
the tuning agent needs: scan types, planner cost, real execution time, and how many
data pages were in PostgreSQL's cache (hit) versus not in PostgreSQL's cache (read; these may
still come from the operating system's file cache rather than the physical disk).
"""
from dataclasses import dataclass, field
from . import config, db


@dataclass
class Profile:
    total_cost: float
    execution_ms: float
    planning_ms: float
    shared_hit_blocks: int
    shared_read_blocks: int
    node_types: list[str] = field(default_factory=list)
    seq_scan_on_table: bool = False
    index_names: list[str] = field(default_factory=list)
    is_bottleneck: bool = False
    reason: str = ""
    plan: dict = field(default_factory=dict)

    @property
    def hit_ratio(self) -> float | None:
        """Buffer cache hit ratio = hit / (hit + read). None if no pages were touched."""
        total = self.shared_hit_blocks + self.shared_read_blocks
        return self.shared_hit_blocks / total if total else None

    @property
    def scan_summary(self) -> str:
        if self.seq_scan_on_table:
            return "Seq Scan (full table)"
        if self.index_names:
            return "; ".join(dict.fromkeys(self.index_names))
        return ", ".join(dict.fromkeys(self.node_types)) or "unknown"


def _walk(node: dict):
    yield node
    for child in node.get("Plans", []) or []:
        yield from _walk(child)


def profile(sql: str) -> Profile:
    result = db.explain(sql, analyze=True)
    root = result["Plan"]
    nodes = list(_walk(root))
    node_types = [n.get("Node Type", "") for n in nodes]
    seq = any(
        n.get("Node Type") == "Seq Scan" and n.get("Relation Name") == config.TABLE for n in nodes
    )
    # e.g. "Index Scan using idx_x" or "Bitmap Index Scan using idx_x"
    index_names = [f'{n["Node Type"]} using {n["Index Name"]}' for n in nodes if n.get("Index Name")]

    p = Profile(
        total_cost=float(root.get("Total Cost", 0.0)),
        execution_ms=float(result.get("Execution Time", 0.0)),
        planning_ms=float(result.get("Planning Time", 0.0)),
        shared_hit_blocks=int(root.get("Shared Hit Blocks", 0)),
        shared_read_blocks=int(root.get("Shared Read Blocks", 0)),
        node_types=node_types,
        seq_scan_on_table=seq,
        index_names=index_names,
        plan=result,
    )
    # Proposal rule: Seq Scan AND (cost > 5,000 OR time > 150 ms)
    slow_cost = p.total_cost > config.COST_THRESHOLD
    slow_time = p.execution_ms > config.TIME_THRESHOLD_MS
    p.is_bottleneck = seq and (slow_cost or slow_time)
    if p.is_bottleneck:
        parts = []
        if slow_cost:
            parts.append(f"cost {p.total_cost:,.0f} > {config.COST_THRESHOLD:,.0f}")
        if slow_time:
            parts.append(f"time {p.execution_ms:,.1f} ms > {config.TIME_THRESHOLD_MS:,.0f} ms")
        p.reason = "Seq Scan with " + " and ".join(parts)
    elif seq:
        p.reason = "Seq Scan, but under both thresholds"
    else:
        p.reason = "No full-table scan"
    return p
