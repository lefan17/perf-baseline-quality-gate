"""基线快照文件：让"人显式设的基线"能离开本机、被 CI 读到。

## 为什么需要这个模块

`baselines` 表是本机 SQLite 里的一行。CI 是干净环境 —— runner 上那个
`quality.db` 是它自己从零建的，**拿不到人在这台机器上设的基线**。
于是流水线上的 R3 一直是「未设置基线，跳过劣化对比」：
门禁的核心价值（抓住"慢慢变慢"）在 CI 里从未生效过。

## 为什么不用 artifact，也不用存储分支

* **artifact 是死的**：`quality-db-and-reports` 由**同一个 run 自己**
  的 `platform-tests` job 上传（`if: always()`）。跨 job 下载它，拿到的
  是本轮刚建的库，`baselines` 表恒空 —— 这正是原来那个缺陷。
* **存储分支要写权限**：workflow 目前是 `permissions: contents: read`。
  要往分支里写，就得给 CI `contents: write`，等于给它一个"改基线"的能力 ——
  而本仓库的硬纪律是**基线只能由人显式设置**
  （见 `quality-gate.yml` 的「恢复基线」步注释）。

快照文件走普通提交：**谁、在哪次提交里动了基线，`git log` 与
`git blame` 都能回答**。这是"显式"的最强形式，而且不需要任何
secret、不需要任何额外权限。

## 文件格式

```json
{"schema": 1, "kind": "perf", "label": "ci-perf", "run_id": "perf-...",
 "set_at": "2026-10-16T14:47:09+00:00", "metrics": {...}, "config": {...},
 "platform": {"platform": "Windows-...", "cpu_count": 8, ...}}
```

`schema` 是版本号。将来改格式时**必须拒绝不认识的版本**，而不是猜着读 ——
一条被误读的基线会安静地比出假的"没劣化"。

## `platform` 是如实记录，不是可比性判据

快照里记了基线是在哪台机器上量的。**它不参与 `check_comparability`**：
`README` 自己写过"换机器后绝对数字全线不同"（runner 上 10 并发 P95 70.62ms /
本机 79.99ms）。如果拿机器不同就把 R3 判成不可比，这条规则在 CI 上会永远
是 `[SKIP]` —— 那正是本次要修的病。

## 但机器不一致必须被**判定链**看见（P-33）

只把机器"印出来给人看"是不够的：2026-10-26 起 CI 连续 8 次定时任务全红，
原因是基线量于 `Linux-6.17.0-1022-azure / 4 核`（Azure），而 runner 已经换成
`Linux-7.0.0-1018-aws`（AWS，`Region: us-east-1`）—— 跨云厂商、跨内核，
绝对值本就不可比，却仍受 10% 容忍带约束。

所以这里提供 `platform_mismatch()`：判定时比一次机器，**不一致就把 R3 降级为
只报数并打醒目警告**（`severity=WARNING`，劣化项与百分比照旧打印、照旧入库），
而不是硬红、也不是判 `[SKIP]`。三条都不动的理由：

* 不硬红 —— 红的是"两台机器不同"，不是代码变慢，会训练所有人忽略红灯；
* 不判 `[SKIP]` —— 那会让 CI 上的 R3 永久无效，等于把已经修好的价值扔掉；
* 不改阈值、不改基线 —— 基线数字本身没错，错的是拿它比不同机器。

重设基线仍然是**人的显式动作**（`baseline set` + `baseline export` + 提交快照），
CI 只提供证据与告警。
"""

from __future__ import annotations

import json
from pathlib import Path

from metrics import store

SCHEMA_VERSION = 1


class SnapshotError(ValueError):
    """快照不可用：文件不在、不是 JSON、版本不认识、必填字段缺失。"""


def snapshot_of(kind: str, label: str, platform_info: dict | None = None) -> dict | None:
    """把库里那条基线读成快照 dict。没有基线时返回 None。"""
    b = store.get_baseline(kind, label)
    if b is None:
        return None
    return {
        "schema": SCHEMA_VERSION,
        "kind": kind,
        "label": label,
        "run_id": b["run_id"],
        "set_at": b["set_at"],
        "metrics": b["metrics"],
        "config": b["config"],
        # 优先用调用方给的「量出这条基线的那台机器」；没给就退回库里存的那份。
        # 两者都没有才写空对象 —— 空对象在判定链里表示「无从判断」，
        # 不会被当成「机器相同」（见 platform_mismatch）。
        "platform": platform_info or b.get("platform") or {},
    }


def dump(snap: dict) -> str:
    """序列化成给人读、给 git diff 看的 JSON（末尾带换行）。"""
    return json.dumps(snap, ensure_ascii=False, indent=2) + "\n"


def parse(text: str) -> dict:
    """解析并校验快照文本。任何一处不对都抛 `SnapshotError`。"""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SnapshotError(f"不是合法的 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise SnapshotError("顶层必须是一个 JSON 对象")
    schema = data.get("schema")
    if schema != SCHEMA_VERSION:
        raise SnapshotError(f"快照格式版本不认识：schema={schema!r}（本工具只认 {SCHEMA_VERSION}）；不要猜着读一条基线")
    for key in ("kind", "label", "metrics", "config"):
        if key not in data:
            raise SnapshotError(f"缺少字段：{key}")
    if not isinstance(data["label"], str) or not data["label"]:
        raise SnapshotError("label 必须是非空字符串")
    if not isinstance(data["metrics"], dict) or not data["metrics"]:
        raise SnapshotError("metrics 必须是非空对象（没有指标的快照当不了基线）")
    if not isinstance(data["config"], dict):
        raise SnapshotError("config 必须是对象（可以是空对象，但写了就要能读）")
    if "platform" in data and not isinstance(data["platform"], dict):
        raise SnapshotError("platform 必须是对象（记录基线是在哪台机器上量的）")
    return data


def load_file(path: Path) -> dict:
    """读快照文件。文件不存在与内容不对同样是 `SnapshotError`（都由调用方如实报错）。"""
    if not path.is_file():
        raise SnapshotError(f"找不到快照文件：{path}")
    return parse(path.read_text(encoding="utf-8"))


def platform_mismatch(baseline_platform: dict | None, current_platform: dict | None) -> str | None:
    """比"基线量在哪台机器"与"本轮在哪台机器"，不一致时返回一句人话，否则 None。

    ## 为什么这个判定必须存在

    2026-10-26 起 `quality-gate.yml` 的定时任务连续 8 次全红，报的是
    `p95_ms +33.9%（基线 53.9）；p99_ms +18.6%（基线 81.1）`。基线量于
    `Linux-6.17.0-1022-azure / 4 核`，而 runner 日志写着本轮是
    `Linux-7.0.0-1018-aws`、`Cloud: AWS`、`Region: us-east-1` ——
    **跨云厂商 + 跨内核**，绝对值本来就不可比，却仍被 10% 的容忍带判成"劣化"。

    ## 为什么不返回"不可比"

    `check_comparability` 一旦把机器算进去，CI 上的 R3 会**永久** `[SKIP]`
    （见模块 docstring）。这里返回的是**告警理由**：判定照做、百分比照打印，
    但这条判据不足以拦人 —— 与 `--r3-advisory` 的语义完全一致。

    ## 缺字段时返回 None

    "没记机器"不是"机器相同"，也不是"机器不同"：老快照没有 `platform`，
    此时无从判断，保持原有行为（正常判劣化）。宁可漏报一次机型漂移，
    也不要凭猜测把一次真劣化降级掉。
    """
    baked = baseline_platform or {}
    now = current_platform or {}
    baked_os, now_os = baked.get("platform"), now.get("platform")
    if not baked_os or not now_os:
        return None
    same_os = baked_os == now_os
    baked_cpu, now_cpu = baked.get("cpu_count"), now.get("cpu_count")
    same_cpu = baked_cpu is None or now_cpu is None or baked_cpu == now_cpu
    if same_os and same_cpu:
        return None
    return f"基线量于 {baked_os} / {baked_cpu} 核，本轮是本机 {now_os} / {now_cpu} 核"


def apply(snap: dict, expect_label: str | None = None, kind: str = "perf") -> dict:
    """把快照写进本机 `baselines` 表，返回写入的那份快照。

    `expect_label` 非空时要求快照的 label 与它一致 —— 防止"把 A 配置的
    基线导进 B label"，那种错会以"配置不可比"的形式出现在很久以后。
    """
    if snap["kind"] != kind:
        raise SnapshotError(f"快照的 kind={snap['kind']!r} 与本命令处理的 kind={kind!r} 不一致")
    if expect_label is not None and snap["label"] != expect_label:
        raise SnapshotError(f"快照是为 label={snap['label']!r} 建的，与 --label {expect_label!r} 不一致")
    store.set_baseline(
        snap["kind"],
        snap["label"],
        str(snap.get("run_id") or "snapshot"),
        snap["metrics"],
        config=snap["config"],
        # 机器一起存回来：否则判定时无从发现"基线是另一台机器量的"，
        # 而这正是 P-33（CI 连续 8 次全红）的根因。
        platform=snap.get("platform") or {},
    )
    return snap
