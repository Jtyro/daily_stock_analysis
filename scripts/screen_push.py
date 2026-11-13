# -*- coding: utf-8 -*-
"""
===================================
选股结果定时推送
===================================

运行内置选股引擎（默认「资金热度」策略），把选出的股票推送到已在 .env 配置的通知渠道。
适合配合系统计划任务使用，例如每个 A 股交易日的 14:45 运行一次，收盘前拿到候选。

本脚本只做三件事：复用 `ScreeningService` 选股、格式化 Markdown、调用 `NotificationService` 推送；
选股逻辑与评分完全复用内置引擎，不在这里重复实现。

推送内容除排名/评分/涨幅外，还会补充：
  * 量比、换手率、流通市值 —— 「资金热度」策略的核心筛选条件
  * why_now 里的事件（公告/新闻线索）
  * 连续入选天数（读历史报告得出，用于区分「持续走强」和「新机会」）
  * 是否已持有 / 已在自选（读持仓账本与 STOCK_LIST，便于快速判断是否需要动手）

选股或推送失败时会额外推送一条 `system_error` 路由的失败告警，避免任务静默漏跑。

使用方法：
    python scripts/screen_push.py                              # 资金热度 / A股 / 3 只
    python scripts/screen_push.py --dry-run                    # 只打印，不落库、不推送
    python scripts/screen_push.py --force                      # 跳过交易日检查
    python scripts/screen_push.py --strategy dual_low --max-results 5

退出码：
    0  正常结束（包含「非交易日跳过」）
    1  选股失败或推送失败
"""
import os
# 代理配置 - 由 USE_PROXY 控制，默认关闭；与 scripts/check_env.py 保持一致
if os.getenv("GITHUB_ACTIONS") != "true" and os.getenv("USE_PROXY", "false").lower() == "true":
    _proxy_host = os.getenv("PROXY_HOST", "127.0.0.1")
    _proxy_port = os.getenv("PROXY_PORT", "10809")
    _proxy_url = f"http://{_proxy_host}:{_proxy_port}"
    os.environ["http_proxy"] = _proxy_url
    os.environ["https_proxy"] = _proxy_url

import argparse
import contextlib
import logging
import re
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import Dict, Optional, Set

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.check_env import _reconfigure_output_stream  # noqa: E402

DEFAULT_STRATEGY = "capital_heat"
DEFAULT_MARKET = "cn"
DEFAULT_MAX_RESULTS = 3

REPORTS_DIR = REPO_ROOT / "reports"
_REPORT_DATE_RE = re.compile(r"_(\d{8})_\d{4}\.md$")
_REPORT_CODE_RE = re.compile(r"\((\d{6})\)")

# Windows SetThreadExecutionState 标志位
_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001


@contextlib.contextmanager
def keep_system_awake():
    """Hold a Windows power request so idle sleep cannot freeze the run.

    Windows 的空闲睡眠只看用户输入，不看 CPU/网络活动：定时任务把电脑唤醒后，
    无人值守状态下约数分钟就会回睡，正在跑的任务会被整个冻结，恢复后才继续
    （2026-10-22 实测：电脑 14:45 睡到 18:16，两条选股任务各延迟 3.5 小时）。
    这里在运行期间持有一个电源请求，结束或异常时必定释放；非 Windows 平台为 no-op。
    """
    kernel32 = None
    if sys.platform == "win32":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            if not kernel32.SetThreadExecutionState(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED):
                logger.warning("防睡眠请求未被接受，本次运行期间电脑仍可能休眠")
                kernel32 = None
        except Exception as exc:  # noqa: BLE001 - 防睡眠失败不应阻断选股
            logger.warning("防睡眠请求异常，本次运行期间电脑仍可能休眠: %s", exc)
            kernel32 = None
    try:
        yield
    finally:
        if kernel32 is not None:
            try:
                kernel32.SetThreadExecutionState(_ES_CONTINUOUS)
            except Exception as exc:  # noqa: BLE001 - 释放失败不影响退出码
                logger.warning("释放防睡眠请求失败: %s", exc)


def configure_console_encoding() -> None:
    """避免在旧版 Windows 代码页下出现 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        _reconfigure_output_stream(stream)


def configure_file_logging(log_path: str) -> None:
    """把日志同时写入文件。

    计划任务直接运行 python（不经 cmd 重定向）时，stdout 无处可去，日志必须由
    脚本自己落盘；这样做同时让任务被 ExecutionTimeLimit 终止时能真正杀掉 python，
    不会像 cmd 包装那样留下孤儿进程。文件日志带完整日期，便于跨天回溯。
    """
    if not log_path:
        return
    target = Path(log_path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(target, mode="a", encoding="utf-8")
    except OSError as exc:
        logger.warning("文件日志启用失败，仅输出到控制台: %s", exc)
        return
    handler.setFormatter(
        logging.Formatter("%(asctime)s | %(levelname)-8s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    )
    logging.getLogger().addHandler(handler)


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("screen_push")


# ---------------------------- 格式化 ----------------------------


def resolve_strategy_label(strategy: str) -> str:
    """把策略 id 换成展示名（如 capital_heat -> 资金热度选股）。"""
    display = strategy
    try:
        from src.services.screening.strategy import list_strategies

        for info in list_strategies():
            if getattr(info, "name", "") == strategy:
                display = getattr(info, "display_name", "") or strategy
                break
    except Exception as exc:  # noqa: BLE001 - 展示名解析失败时回退到策略 id
        logger.warning("策略展示名解析失败，回退使用 id: %s", exc)
    return f"{display}选股" if not display.endswith("选股") else display


def _format_amount(value) -> str:
    """把成交额（元）格式化为易读的亿/万。"""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return "-"
    if amount >= 1e8:
        return f"{amount / 1e8:.2f}亿"
    if amount >= 1e4:
        return f"{amount / 1e4:.2f}万"
    return f"{amount:.0f}"


def _format_pct(value) -> str:
    try:
        pct = float(value)
    except (TypeError, ValueError):
        return "-"
    return f"{pct:+.2f}%"


def _format_number(value, digits: int = 2, suffix: str = "") -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "-"
    return f"{number:.{digits}f}{suffix}"


def _raw_of(item: dict) -> dict:
    """引擎把原始快照字段放在 raw 里（量比/换手率/市值等）。"""
    raw = item.get("raw")
    return raw if isinstance(raw, dict) else {}


def _explanation_text(value) -> str:
    """入选理由可能是字符串、结构化解释块或它们的列表，统一抽成可读文本。"""
    if not value:
        return ""
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, dict):
        for key in ("text", "content"):
            text = _explanation_text(value.get(key))
            if text:
                return text
        return ""
    if isinstance(value, (list, tuple)):
        parts = []
        for entry in value:
            text = _explanation_text(entry)
            if text and text not in parts:
                parts.append(text)
        return "；".join(parts)
    return ""


def _pick_reason(item: dict) -> str:
    """优先使用可读性更好的入选理由，避免把结构化对象直接打印出来。"""
    for key in ("why_selected", "ranking_reason", "reason"):
        text = _explanation_text(item.get(key))
        if text:
            return text[:200]
    return ""


def _pick_event(item: dict) -> str:
    """从 why_now 的事件条目提取一行催化剂线索。"""
    entries = item.get("why_now")
    if not isinstance(entries, (list, tuple)):
        return ""
    for entry in entries:
        if isinstance(entry, dict) and str(entry.get("code") or "") == "event":
            text = _explanation_text(entry.get("text"))
            if text:
                return text[:80]
    return ""


def _normalize_code(code) -> str:
    """把 SH600519 / 600519.SH / hk00700 统一成裸代码，便于跨来源比对。"""
    text = str(code or "").strip().upper()
    if not text:
        return ""
    text = text.split(".")[0]
    for prefix in ("SH", "SZ", "HK"):
        if text.startswith(prefix) and len(text) > len(prefix):
            return text[len(prefix):]
    return text


# ---------------------------- 上下文数据 ----------------------------


def load_pick_history(strategy: str, before: date) -> Dict[date, Set[str]]:
    """读取历史选股报告，得到「日期 -> 入选代码集合」。只统计 before 之前的日期。"""
    history: Dict[date, Set[str]] = {}
    try:
        paths = sorted(REPORTS_DIR.glob(f"screen_{strategy}_*.md"))
    except OSError as exc:
        logger.warning("读取历史选股报告失败: %s", exc)
        return history
    for path in paths:
        match = _REPORT_DATE_RE.search(path.name)
        if not match:
            continue
        try:
            report_date = datetime.strptime(match.group(1), "%Y%m%d").date()
        except ValueError:
            continue
        if report_date >= before:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        codes = {_normalize_code(code) for code in _REPORT_CODE_RE.findall(text)}
        if codes:
            history.setdefault(report_date, set()).update(codes)
    return history


def consecutive_streak(code: str, history: Dict[date, Set[str]], today: date) -> int:
    """统计该代码截至今天之前、连续出现在多少份历史报告里。"""
    streak = 0
    for report_date in sorted(history, reverse=True):
        if report_date >= today:
            continue
        if code in history[report_date]:
            streak += 1
        else:
            break
    return streak


def load_holding_codes() -> Set[str]:
    """读取持仓账本中数量大于 0 的标的；失败时安静返回空集合。"""
    try:
        from src.services.portfolio_service import PortfolioService

        snapshot = PortfolioService().get_portfolio_snapshot(
            include_realtime=False,
            read_only=True,
        )
    except Exception as exc:  # noqa: BLE001 - 持仓读取失败不应影响推送
        logger.warning("读取持仓失败，跳过「已持有」标记: %s", exc)
        return set()
    codes: Set[str] = set()
    for account in snapshot.get("accounts") or []:
        for position in account.get("positions") or []:
            try:
                quantity = float(position.get("quantity") or 0)
            except (TypeError, ValueError):
                quantity = 0.0
            if quantity > 0:
                codes.add(_normalize_code(position.get("symbol")))
    codes.discard("")
    return codes


def load_watchlist_codes(config) -> Set[str]:
    """读取 STOCK_LIST 作为自选集合。"""
    codes = {_normalize_code(code) for code in (getattr(config, "stock_list", None) or [])}
    codes.discard("")
    return codes


# ---------------------------- 渲染 ----------------------------


def build_markdown(
    result: dict,
    *,
    strategy_label: str,
    max_results: int,
    now: datetime,
    history: Optional[Dict[date, Set[str]]] = None,
    holding_codes: Optional[Set[str]] = None,
    watchlist_codes: Optional[Set[str]] = None,
) -> str:
    """把选股结果渲染成适合通知渠道的紧凑 Markdown。"""
    candidates = result.get("candidates") or []
    history = history or {}
    holding_codes = holding_codes or set()
    watchlist_codes = watchlist_codes or set()

    lines = [
        f"## 📊 {strategy_label} · A股",
        f"**{now:%Y-%m-%d %H:%M}** ｜ 候选 "
        f"{result.get('after_filter_count') or result.get('candidate_count') or '-'} "
        f"→ 入选 **{len(candidates)}** 只",
    ]

    if not candidates:
        lines.append("")
        lines.append("本次没有符合条件的标的。")
    else:
        for item in candidates[:max_results]:
            rank = item.get("rank") or "-"
            name = item.get("name") or ""
            code = item.get("code") or ""
            normalized = _normalize_code(code)
            raw = _raw_of(item)
            score = item.get("score")
            score_text = f"{float(score):.1f}" if isinstance(score, (int, float)) else "-"

            lines.append("")
            lines.append(f"**{rank}. {name} ({code})**　评分 {score_text}")
            lines.append(
                f"现价 {item.get('price', '-')} ｜ 涨幅 {_format_pct(item.get('change_pct'))} "
                f"｜ 成交额 {_format_amount(item.get('amount'))}"
            )
            # 量比 / 换手率是「资金热度」策略的硬性筛选条件，市值帮助判断体量
            metrics = [
                f"量比 {_format_number(raw.get('volume_ratio'))}",
                f"换手 {_format_number(raw.get('turnover_rate'), suffix='%')}",
                f"流通市值 {_format_amount(raw.get('circ_mv') or raw.get('total_mv'))}",
            ]
            lines.append(" ｜ ".join(metrics))

            tags = []
            streak = consecutive_streak(normalized, history, now.date())
            if streak > 0:
                tags.append(f"🔁 连续第 {streak + 1} 天入选")
            else:
                tags.append("🆕 新入选")
            if normalized in holding_codes:
                tags.append("📌 已持有")
            elif normalized in watchlist_codes:
                tags.append("👀 在自选")
            lines.append(" ｜ ".join(tags))

            event = _pick_event(item)
            if event:
                lines.append(f"📰 {event}")

            reason = _pick_reason(item)
            if reason:
                lines.append(f"入选理由：{reason}")

    # 告警面向通知渠道，需要收敛：快照源回退属于环境性诊断噪音（例如东财不可达），
    # 每天都可能出现，放进推送只会淹没真正重要的降级信息（如 LLM 排序失败）。
    warnings = []
    for raw_warning in (result.get("warnings") or []):
        text = " ".join(str(raw_warning).split())
        if not text or text.startswith("Snapshot source fallback"):
            continue
        if text not in warnings:
            warnings.append(text)
    if warnings:
        lines.append("")
        summary = "；".join(warnings[:2])
        if len(warnings) > 2:
            summary += f"（另有 {len(warnings) - 2} 条见报告）"
        lines.append(f"> ⚠️ {summary[:150]}{'…' if len(summary) > 150 else ''}")

    lines.append("")
    lines.append(
        f"> 策略 {result.get('strategy') or '-'} v{result.get('strategy_version') or '-'}"
        f" ｜ 快照源 {result.get('snapshot_source') or '-'}"
        f" ｜ 运行 {result.get('run_id') or '-'}"
    )
    lines.append("> 仅为程序化筛选结果，不构成投资建议。")
    return "\n".join(lines)


def build_failure_markdown(*, reason: str, args, now: datetime, hint: str = "") -> str:
    """渲染失败告警正文。"""
    lines = [
        "## ⚠️ 选股任务失败",
        f"**{now:%Y-%m-%d %H:%M}** ｜ 策略 {args.strategy} ｜ 市场 {args.market}"
        f" ｜ 目标 {args.max_results} 只",
        "",
        f"原因：{reason[:300]}",
    ]
    if hint:
        lines.append(hint)
    lines.append("")
    lines.append("> 计划任务已配置失败自动重试；仍失败时请查看 logs/screen_push.log")
    return "\n".join(lines)


def notify_failure(*, reason: str, args, now: datetime, hint: str = "") -> None:
    """推送失败告警。任何异常都在内部吞掉，绝不改变脚本退出码。"""
    try:
        from src.notification import NotificationService

        notifier = NotificationService()
    except Exception as exc:  # noqa: BLE001 - 通知服务不可用时只能写日志
        logger.warning("失败告警：通知服务不可用: %s", exc)
        return

    markdown = build_failure_markdown(reason=reason, args=args, now=now, hint=hint)
    try:
        notifier.save_report_to_file(markdown, f"screen_failure_{now:%Y%m%d_%H%M}.md")
    except Exception as exc:  # noqa: BLE001 - 保存失败不影响推送
        logger.warning("失败告警保存失败: %s", exc)

    if not notifier.is_available():
        logger.warning("失败告警：未配置任何通知渠道，无法发送")
        return
    try:
        # system_error 是独立路由类型；未配置路由时会回退到全部已配置渠道
        if notifier.send(markdown, route_type="system_error"):
            logger.info("失败告警已推送")
        else:
            logger.warning("失败告警推送失败")
    except Exception as exc:  # noqa: BLE001 - 告警失败不影响退出码
        logger.warning("失败告警推送异常: %s", exc)


# ---------------------------- 入口 ----------------------------


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="运行内置选股引擎并推送结果到已配置的通知渠道",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--strategy", default=DEFAULT_STRATEGY, help=f"策略 id（默认 {DEFAULT_STRATEGY}）")
    parser.add_argument("--market", default=DEFAULT_MARKET, help=f"市场（默认 {DEFAULT_MARKET}）")
    parser.add_argument(
        "--max-results", type=int, default=DEFAULT_MAX_RESULTS,
        help=f"返回数量（默认 {DEFAULT_MAX_RESULTS}）",
    )
    parser.add_argument("--title", default="", help="报告标题覆盖（默认按策略展示名生成，如「资金热度选股」）")
    parser.add_argument("--dry-run", action="store_true", help="只打印结果，不落库、不推送")
    parser.add_argument("--force", action="store_true", help="跳过交易日检查，强制执行")
    parser.add_argument("--log-file", default="", help="附加日志文件路径（计划任务直接运行 python 时用于留痕）")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    configure_console_encoding()
    args = parse_args(argv)
    configure_file_logging(args.log_file)
    now = datetime.now()

    # --- 交易日闸门：非交易日直接跳过，避免周末/节假日推送噪音 ---
    if not args.force:
        try:
            from src.core.trading_calendar import is_market_open

            if not is_market_open(args.market, date.today()):
                logger.info("%s 市场 %s 非交易日，跳过本次选股推送", date.today(), args.market)
                return 0
        except Exception as exc:  # noqa: BLE001 - 日历不可用时 fail-open，继续执行
            logger.warning("交易日检查失败，按交易日继续执行: %s", exc)

    try:
        from src.config import get_config
        from src.services.screening_service import ScreeningService
        from src.storage import DatabaseManager

        config = get_config()
        db_manager = DatabaseManager.get_instance()
        service = ScreeningService(config=config, db_manager=db_manager)
    except Exception as exc:  # noqa: BLE001 - 初始化失败需要可见的失败
        logger.error("初始化选股服务失败: %s", exc, exc_info=True)
        if not args.dry_run:
            notify_failure(reason=f"初始化选股服务失败: {exc}", args=args, now=now)
        return 1

    logger.info(
        "开始选股: strategy=%s market=%s max_results=%s",
        args.strategy, args.market, args.max_results,
    )
    started = time.time()
    try:
        result = service.screen(
            strategy=args.strategy,
            market=args.market,
            max_results=args.max_results,
        )
    except Exception as exc:  # noqa: BLE001 - 选股失败必须非零退出，便于计划任务告警
        logger.error("选股执行失败: %s", exc, exc_info=True)
        if not args.dry_run:
            notify_failure(reason=f"选股执行失败: {exc}", args=args, now=now)
        return 1

    elapsed = time.time() - started
    candidates = result.get("candidates") or []
    logger.info("选股完成，耗时 %.1fs，入选 %d 只", elapsed, len(candidates))

    # 上下文：历史入选（连续天数）、持仓、自选。任一失败都只是少一个标记。
    history = load_pick_history(args.strategy, before=now.date())
    holding_codes = load_holding_codes()
    watchlist_codes = load_watchlist_codes(config)

    markdown = build_markdown(
        result,
        strategy_label=args.title.strip() or resolve_strategy_label(args.strategy),
        max_results=args.max_results,
        now=now,
        history=history,
        holding_codes=holding_codes,
        watchlist_codes=watchlist_codes,
    )

    if args.dry_run:
        print("\n" + "=" * 60)
        print(markdown)
        print("=" * 60)
        print("\n--dry-run：未落库、未推送")
        return 0

    # --- 保存并推送：任一环节失败都只记 warning，不影响另一环节 ---
    try:
        from src.notification import NotificationService

        notifier = NotificationService()
    except Exception as exc:  # noqa: BLE001 - 通知服务不可用不应让选股结果丢失
        logger.error("通知服务初始化失败，选股结果未推送:\n%s\n%s", exc, markdown)
        notify_failure(reason=f"通知服务初始化失败: {exc}", args=args, now=now)
        return 1

    filename = f"screen_{args.strategy}_{now:%Y%m%d_%H%M}.md"
    try:
        path = notifier.save_report_to_file(markdown, filename)
        logger.info("选股报告已保存: %s", path)
    except Exception as exc:  # noqa: BLE001 - 保存失败不阻断推送
        logger.warning("选股报告保存失败: %s", exc)

    if not notifier.is_available():
        logger.warning("未配置任何通知渠道，跳过推送")
        return 0

    try:
        if notifier.send(markdown, route_type="report"):
            logger.info("选股结果推送成功")
            return 0
        logger.error("选股结果推送失败")
        notify_failure(
            reason="选股结果推送失败（选股本身已成功，结果见 reports 目录）",
            args=args,
            now=now,
        )
        return 1
    except Exception as exc:  # noqa: BLE001 - 推送异常按失败处理
        logger.error("选股结果推送异常: %s", exc, exc_info=True)
        notify_failure(reason=f"选股结果推送异常: {exc}", args=args, now=now)
        return 1


if __name__ == "__main__":
    # 覆盖选股、渲染、保存、推送的全过程（含交易日早退）
    with keep_system_awake():
        sys.exit(main())
