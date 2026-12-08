"""本地管理页（§19.1 五页面 + §17.1 确认路由）。

- 仅监听 127.0.0.1；独立会话 cookie + CSRF token + Origin/Host 检查。
- GET 无副作用；POST 才能确认；一次性确认凭证不进模型上下文。
- prepare/confirm 分离：这里是人类确认的唯一入口；MCP 模型层不可达。
- 所有模型/账单可控的插值一律经 ``e()``（html.escape）转义：案件标题、资产名、
  条款、issue 文案、决定理由等，绝不裸插进 HTML——否则模型可注入 <script> 读走
  同页 CSRF token 并自行 POST /confirm，等于把「必须人类确认」交还给模型。
- 界面文案英文件默认、中文为备用（``freight_core.i18n``，按 Accept-Language /
  FREIGHT_LANG / LANG 解析）；确认依据与计算值不受语言影响。

页面：
  /                          案件首页（账期/主体/承运商/覆盖/版本，不给"节省金额"大字）
  /cases/{id}                案件详情（导入与映射页）
  /cases/{id}/issues         差异工作台（分区展示，不可比金额不混入差额榜）
  /cases/{id}/review/{run}/{group}  证据复核页（四栏：原账单/运输凭证/规则公式/决定）
  /cases/{id}/versions       版本与导出页（新旧差异、未解决项、导出确认）
  /admin/confirmations       待确认列表
  POST /admin/confirmations/{id}/confirm   确认路由（CSRF+会话+一次性凭证）
  POST /admin/cases/{id}/freeze            冻结确认
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sys
import uuid
from html import escape as _escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

REPO_ROOT = Path(__file__).resolve().parents[1]
# 开发树布局才把 src/ 插进 sys.path；pip/uvx 安装后 freight_core 已可直接导入。
if (REPO_ROOT / "src" / "freight_core").is_dir():
    sys.path.insert(0, str(REPO_ROOT / "src"))

from freight_core.i18n import resolve_lang, t  # noqa: E402
from freight_core.overview import format_yuan, load_run_overview  # noqa: E402
from freight_core.reconcile.sources import location_text  # noqa: E402
from freight_core.service import ReconciliationService  # noqa: E402
from freight_core.errors import FreightError, NotFound  # noqa: E402

DEFAULT_ROOT = os.environ.get(
    "FREIGHT_RECON_ROOT",
    str(Path.home() / ".local" / "share" / "freight-reconciliation"))

# 只有回环地址算同源（本服务仅 bind 127.0.0.1）。
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

_PAGE = """<!doctype html><html lang="{lang}"><meta charset=utf-8>
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
body{{font-family:-apple-system,sans-serif;margin:2em;color:#222}}
table{{border-collapse:collapse;margin:1em 0}}td,th{{border:1px solid #ccc;padding:4px 10px;font-size:14px}}
h1{{font-size:20px}}h2{{font-size:16px}} .warn{{color:#b00}} .ok{{color:#070}}
form{{display:inline}} button{{padding:4px 12px}} nav a{{margin-right:1em}}
.badge{{background:#eee;border-radius:4px;padding:2px 6px;font-size:12px}}
.summary{{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:10px;max-width:1000px}}
.summary div{{border:1px solid #ccd6dc;border-radius:6px;padding:10px;background:#f7fafb}}
.summary dd{{font-size:1.22rem;font-weight:650;margin:4px 0 0;font-variant-numeric:tabular-nums}}
.priorities{{max-width:1000px;padding-left:1.65rem}}
.priorities li{{padding:10px 5px;border-bottom:1px solid #ccd6dc;overflow-wrap:anywhere}}
.priorities p{{margin:0.35em 0}} .table-scroll{{overflow-x:auto}}
textarea{{box-sizing:border-box;width:min(45em,100%);padding:8px}}
details{{margin:0.5em 0}}
</style>
<nav><a href="/">{nav_home}</a><a href="/admin/confirmations">{nav_pending}</a></nav>
{body}"""

_FORM = """<form method=post action="{action}"><input type=hidden name=csrf value="{csrf}">
{fields}<button {disabled}>{label}</button></form>"""


def e(value) -> str:
    """HTML 转义任意模型/文件来源的值（quote=True 同时覆盖属性上下文）。"""
    if value is None:
        return ""
    return _escape(str(value), quote=True)


def te(key: str, lang: str, **fields) -> str:
    """取文案并转义：用于自身不含标记的标签/取值文本节点。"""
    return e(t(key, lang, **fields))


def _heads(keys: tuple[str, ...], lang: str) -> str:
    return "".join(f"<th>{te(k, lang)}</th>" for k in keys)


def _ui(lang: str, zh: str, en: str) -> str:
    return zh if lang.startswith("zh") else en


def _segment(value: str) -> str:
    return quote(value, safe="")


def _money(value: int | None, lang: str, *, signed: bool = False) -> str:
    if value is None:
        return te("value.unknown", lang)
    return e(format_yuan(value, signed=signed) + _ui(lang, " 元", " CNY"))


def _location_markup(item: dict, lang: str, *, separator: str) -> str:
    locations = item["bill_locations"]
    texts = []
    for line in locations[:8]:
        text = line["locator"] or f'{line["line_id"]} ({t("value.unknown", lang)})'
        if amount_column := line.get("original_columns", {}).get("amount_minor"):
            text += f' · {_ui(lang, "原金额列", "Original amount column")} {amount_column}'
        texts.append(e(text))
    if len(locations) > 8:
        texts.append(e(_ui(lang, f"共 {len(locations)} 行，点组号查看全部。",
                           f"{len(locations)} lines in all. Open the group to see every row.")))
    return separator.join(texts)


def _summary_markup(view: dict, lang: str) -> str:
    def name(zh, en):
        return _ui(lang, zh, en)

    ratio = view["amount_coverage_ratio"]
    coverage = f"{ratio:.2%}" if ratio is not None else t("value.unknown", lang)
    comparable = view["comparable_line_count"]
    total = view["bill_line_count"]
    checked = (f"{comparable} / {total}" if comparable is not None and total is not None
               else t("value.unknown", lang))
    fields = [
        (name("已核对账单行", "Comparable bill lines"), e(checked)),
        (name("账单净额", "Bill net"), _money(view["bill_total_minor"], lang)),
        (name("可比账单", "Comparable bills"), _money(view["comparable_billed_minor"], lang)),
        (name("不可比账单", "Non-comparable bills"), _money(view["noncomparable_billed_minor"], lang)),
        (name("待补证账单", "Bills awaiting evidence"), _money(view["pending_evidence_billed_minor"], lang)),
        (name("原始正向差额", "Original positive difference"),
         _money(view["positive_difference_minor"], lang, signed=True)),
        (name("原始反向差额", "Original negative difference"), _money(view["negative_difference_minor"], lang)),
        (name("原始净差额", "Original net difference"), _money(view["net_difference_minor"], lang, signed=True)),
    ]
    if view["excluded_line_count"]:
        fields.append((name("明确排除", "Explicitly excluded"), _money(view["excluded_billed_minor"], lang)))
    if not view["amount_complete"]:
        fields.append((name("已解析账单净额", "Parsed bill net"), _money(view["parsed_bill_total_minor"], lang)))
    cards = "".join(f"<div><dt>{e(label)}</dt><dd>{val}</dd></div>" for label, val in fields)
    basis = name("已核对按产生可比结果的账单行计。已解析账单的绝对金额覆盖率",
                 "Checked lines are those with comparable results. Coverage of absolute parsed bill amounts")
    caveat = name("待补证按履约或费用凭证缺漏或冲突的核算组计账单净额，每组一次。其中已可比",
                  "Bills awaiting evidence sum each group with missing or conflicting proof once. Already comparable")
    overlap = _money(view["pending_evidence_comparable_billed_minor"], lang)
    return (f'<section aria-labelledby="summary"><h2 id="summary">{e(name("本账期核对摘要", "Period summary"))}</h2>'
            f'<dl class=summary>{cards}</dl><p>{e(basis)} {e(coverage)}.</p>'
            f'<p>{e(caveat)} {overlap}.</p></section>')


class AdminState:
    def __init__(self, root: str):
        self.service = ReconciliationService(root)
        self.sessions: dict[str, str] = {}  # cookie -> csrf
        self.password = os.environ.get("FREIGHT_ADMIN_TOKEN")
        if not self.password:
            raise RuntimeError("FREIGHT_ADMIN_TOKEN is required")


STATE: AdminState | None = None


def _rows_to_dicts(rows) -> list[dict]:
    return [dict(r) for r in rows]


class Handler(BaseHTTPRequestHandler):
    def finish(self) -> None:
        try:
            super().finish()
        finally:
            STATE.service.db.close()

    def log_message(self, fmt, *args):  # 安静日志；不落整表/隐私（§20.2）
        sys.stderr.write("admin: " + fmt % args + "\n")

    # ------------------------------------------------------------- 基础
    def _lang(self) -> str:
        """每请求解析界面语言：FREIGHT_LANG → Accept-Language → LANG → 英文。"""
        return resolve_lang(self.headers.get("Accept-Language"))

    def _session(self):
        cookies = self.headers.get("Cookie", "")
        token = None
        for part in cookies.split(";"):
            if part.strip().startswith("fsession="):
                token = part.split("=", 1)[1].strip()
        return token if token in STATE.sessions else None

    def _check_origin(self) -> bool:
        """同源校验按**解析后的 host** 精确比对，不做后缀匹配。

        ``origin.endswith(host)`` 会放过 ``http://evil-127.0.0.1.example``：浏览器视其为
        跨源，但后缀匹配判定通过，于是外部页面能带着会话发起写请求。这里改为解析 Origin
        的 scheme/host/port 与 Host 头双重比对，端口必须等于本服务实际监听端口。
        """
        origin = self.headers.get("Origin")
        if origin is None:
            return True  # 同源表单（非浏览器客户端也走会话+CSRF）
        parsed = urlparse(origin)
        if parsed.scheme not in ("http", "https"):
            return False
        if parsed.hostname not in LOOPBACK_HOSTS:
            return False
        bound_port = getattr(self.server, "server_port", None)
        if parsed.port is not None and bound_port is not None and parsed.port != bound_port:
            return False
        host_header = (self.headers.get("Host") or "").strip()
        if host_header.startswith("["):  # IPv6 字面量 [::1]:8765
            host_name = host_header.partition("]")[0][1:]
        else:
            host_name = host_header.rsplit(":", 1)[0]
        return host_name.strip().lower() in LOOPBACK_HOSTS

    def _csrf_ok(self, form: dict) -> bool:
        session = self._session()
        return session is not None and form.get("csrf") == STATE.sessions[session]

    def _html(self, body: str, status: int = 200, headers: dict | None = None) -> None:
        lang = self._lang()
        data = _PAGE.format(lang=e(lang), title=te("page.title", lang),
                            nav_home=te("nav.home", lang),
                            nav_pending=te("nav.pending", lang), body=body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Frame-Options", "DENY")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, location: str, headers: dict | None = None) -> None:
        self.send_response(303)
        self.send_header("Location", location)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def _form(self, action: str, label: str, disabled: bool = False,
              fields: dict | None = None) -> str:
        session = self._session()
        csrf = STATE.sessions.get(session, "")
        dis = "disabled" if disabled else ""
        hidden = "".join(f'<input type=hidden name="{e(key)}" value="{e(val)}">'
                         for key, val in (fields or {}).items())
        return _FORM.format(action=e(action), csrf=e(csrf), label=e(label), disabled=dis,
                            fields=hidden)

    # ------------------------------------------------------------- GET
    def do_GET(self):
        if self._session() is None:
            return self._login_page()
        request = urlparse(self.path)
        path = request.path
        try:
            if path == "/":
                return self._page_home()
            m = [unquote(segment) for segment in path.split("/")]
            if path == "/admin/confirmations":
                return self._page_confirmations()
            if len(m) == 3 and m[1] == "cases":
                return self._page_case(m[2])
            if len(m) == 4 and m[1] == "download":
                return self._download_export(m[2], m[3])
            if len(m) == 4 and m[1] == "cases" and m[3] == "issues":
                return self._page_issues(m[2], parse_qs(request.query))
            if len(m) == 4 and m[3] == "versions":
                return self._page_versions(m[2])
            if len(m) == 6 and m[3] == "review":
                return self._page_review(m[2], m[4], m[5])
            return self._html("<h1>404</h1>", 404)
        except FreightError as exc:
            lang = self._lang()
            return self._html(f'<h1 class=warn>{te("error.heading", lang)}</h1>'
                              f'<p class=warn>{e(exc.message)}</p>', 400)

    def _download_export(self, export_id: str, name: str) -> None:
        if not re.fullmatch(r"EXP-[0-9a-f]{12}", export_id):
            return self._html("<h1>404</h1>", 404)
        types = {
            f"{export_id}.xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            f"{export_id}.md": "text/markdown; charset=utf-8",
        }
        if name not in types:
            return self._html("<h1>404</h1>", 404)
        svc = STATE.service
        try:
            data = svc.exports.read_artifact(svc.workspace_id, export_id, name)
        except NotFound:
            return self._html("<h1>404</h1>", 404)

        self.send_response(200)
        self.send_header("Content-Type", types[name])
        self.send_header("Content-Disposition", f'attachment; filename="{name}"')
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _login_page(self, error: str = "") -> None:
        lang = self._lang()
        self._html(f'<h1>{te("login.title", lang)}</h1>\n'
                   '<form method=post action="/admin/login">'
                   f'{te("login.token_label", lang)}: <input type=password name=token>\n'
                   f'<input type=submit value="{te("login.submit", lang)}"></form>'
                   f'<p class=warn>{e(error)}</p>\n'
                   f'<p>{te("login.note", lang)}</p>')

    def _page_home(self) -> None:
        lang = self._lang()
        na = t("value.none_dash", lang)
        cases = _rows_to_dicts(STATE.service.db.conn.execute(
            "SELECT * FROM cases WHERE workspace_id=? ORDER BY created_at DESC",
            (STATE.service.workspace_id,)).fetchall())
        rows = "".join(
            f'<tr><td><a href="/cases/{e(c["id"])}">{e(c["title"])}</a></td>'
            f'<td>{e(c["carrier_id"])}</td><td>{e(c["period_from"])}~{e(c["period_to"])}</td>'
            f'<td><span class=badge>{e(c["status"])}</span></td>'
            f'<td>{te("th.revision", lang)} {e(c["case_revision"])}</td>'
            f'<td>{e(c["currency"])}/{e(c["amount_basis"])}</td></tr>' for c in cases)
        self._html(f'<h1>{te("home.title", lang)}</h1><table><tr>'
                   + _heads(("th.case", "th.carrier", "th.period", "th.status",
                             "th.revision", "th.currency_basis"), lang)
                   + f'</tr>{rows or "<tr><td colspan=6>" + e(na) + "</td></tr>"}</table>'
                   + f'<p>{te("home.note", lang)}</p>')

    def _page_case(self, case_id: str) -> None:
        lang = self._lang()
        svc = STATE.service
        case = svc.get_case(case_id)
        assets = _rows_to_dicts(svc.db.conn.execute(
            "SELECT * FROM assets WHERE case_id=?", (case_id,)).fetchall())
        rows = "".join(
            f'<tr><td>{e(a["id"])}</td><td>{e(a["kind"])}</td><td>{e(a["original_name"])}</td>'
            f'<td>{e(a["detail_rows"])}</td><td>{e(a["parse_error_rows"])}</td>'
            f'<td>{t("integrity.complete", lang) if a["amount_complete"] else "<b class=warn>" + te("integrity.incomplete", lang) + "</b>"}</td></tr>'
            for a in assets)
        latest = svc.db.conn.execute(
            "SELECT * FROM runs WHERE case_id=? ORDER BY rowid DESC"
            " LIMIT 1", (case_id,)).fetchone()
        run_link = (f'<a href="/cases/{e(case_id)}/versions">'
                    + te("case.run_link", lang, run_id=latest["run_id"], status=latest["status"])
                    + "</a>") if latest else te("case.no_run", lang)
        summary = ""
        if latest is not None:
            view = load_run_overview(svc.db, latest)
            summary = _summary_markup(view, lang) + self._priority_markup(case_id, view, lang)
        else:
            next_step = _ui(lang, "导入账单、运输台账和费率并运行对账，查看本账期的金额和覆盖。",
                            "Import bills, trips and rates and run reconciliation to see amounts and coverage.")
            summary = f'<p>{e(next_step)}</p>'
        self._html(f'<h1>{te("case.heading", lang, title=case["title"])}</h1>\n'
                   f'<p>{e(case["workspace_id"])} / {e(case["carrier_id"])} / '
                   f'{e(case["period_from"])} ~ {e(case["period_to"])} / '
                   f'{e(case["currency"])} {e(case["amount_basis"])} / '
                   f'<span class=badge>{e(case["status"])}</span></p>\n'
                   f'<p>{te("case.latest_run", lang)}{run_link}</p>\n'
                   f'{summary}'
                   f'<h2>{te("case.h2_intake", lang)}</h2>\n'
                   "<table><tr>"
                   + _heads(("th.asset", "th.kind", "th.filename", "th.detail_rows",
                             "th.failed_rows", "th.amount_integrity"), lang)
                   + f'</tr>{rows}</table>\n'
                   f'<h2>{te("case.h2_issues", lang)}</h2>'
                   f'<p><a href="/cases/{e(case_id)}/issues">'
                   f'{te("case.goto_issues", lang)}</a></p>')

    def _priority_markup(self, case_id: str, view: dict, lang: str) -> str:
        base = f"/cases/{_segment(case_id)}/issues"
        rank = view["priority"]
        active_amount = ' aria-current="true"' if rank == "amount" else ""
        active_evidence = ' aria-current="true"' if rank == "evidence" else ""
        title = _ui(lang, "先处理的核算组", "Groups to handle first")
        amount = _ui(lang, "按金额", "By amount")
        evidence = _ui(lang, "按缺证", "By missing evidence")
        all_groups = _ui(lang, "查看全部待核组", "View all groups to review")
        note = (_ui(lang, "凭证冲突优先，其次是缺失凭证，再看账单净额的绝对值。",
                    "Evidence conflicts come first, then missing evidence, ranked by absolute billed net.")
                if rank == "evidence" else
                _ui(lang, "已知原始差额按绝对值优先。其余按账单净额的绝对值排序。",
                    "Rank by absolute raw difference first, then by absolute billed net."))
        items = ""
        for item in view["priorities"]:
            link = f"/cases/{_segment(case_id)}/review/{_segment(view['run_id'])}/{_segment(item['group_id'])}"
            locations = _location_markup(item, lang, separator=", ")
            items += (
                f'<li><a href="{e(link)}">{e(item["group_id"])}</a>'
                f'<p>{e(_ui(lang, "账单净额", "Bill net"))} {_money(item["billed_minor"], lang)} · '
                f'{e(_ui(lang, "原始差额", "Raw difference"))} {_money(item["delta_minor"], lang, signed=True)}</p>'
                f'<p>{e(_ui(lang, "原因", "Why"))}　{e(item["reason"])}</p>'
                f'<p>{e(_ui(lang, "账单原始行", "Original bill lines"))}　{locations or te("value.unknown", lang)}</p>'
                f'<p>{e(_ui(lang, "下一步", "Next step"))}　{e(item["next_step"])}</p></li>'
            )
        no_groups = _ui(lang, "当前没有待核组。", "There are no groups to review in this run.")
        all_link = (f'<p><a href="{e(base)}?priority={rank}#all-groups">{e(all_groups)}'
                    f'（{view["priority_group_count"]}）</a></p>' if view["priority_group_count"] else "")
        return (f'<section aria-labelledby="priorities"><h2 id="priorities">{e(title)}</h2>'
                f'<nav><a href="{e(base)}?priority=amount#priorities"{active_amount}>{e(amount)}</a>'
                f'<a href="{e(base)}?priority=evidence#priorities"{active_evidence}>{e(evidence)}</a></nav>'
                f'<p>{e(note)}</p>'
                + (f'<ol class=priorities>{items}</ol>' if items else f'<p>{e(no_groups)}</p>')
                + all_link + "</section>")

    def _page_issues(self, case_id: str, query: dict) -> None:
        lang = self._lang()
        svc = STATE.service
        svc.get_case(case_id)
        run = svc.db.conn.execute(
            "SELECT * FROM runs WHERE case_id=? ORDER BY rowid DESC LIMIT 1",
            (case_id,)).fetchone()
        if run is None:
            return self._html(f'<h1>{te("issues.title", lang, run_id="—")}</h1>'
                              f'<p>{te("issues.no_run", lang)}</p>')
        rank = "evidence" if query.get("priority") == ["evidence"] else "amount"
        requested_offset = query.get("offset", ["0"])[0]
        offset = int(requested_offset) if re.fullmatch(r"[0-9]{1,9}", requested_offset) else 0
        page_size = 25
        view = load_run_overview(svc.db, run, priority=rank, offset=offset, limit=page_size)
        top = (load_run_overview(svc.db, run, priority=rank) if offset
               else {**view, "priorities": view["priorities"][:3]})
        base = f"/cases/{_segment(case_id)}"
        rows = []
        for item in view["priorities"]:
            link = f"{base}/review/{_segment(run['run_id'])}/{_segment(item['group_id'])}"
            locator = _location_markup(item, lang, separator="<br>")
            comparison = (_ui(lang, "可比", "Comparable") if item["comparison_status"] == "COMPARABLE"
                          else t("value.not_comparable", lang))
            evidence = {
                "COMPLETE": _ui(lang, "未标记缺漏", "No gap flagged"),
                "MISSING": _ui(lang, "缺证", "Missing"),
                "CONFLICT": _ui(lang, "凭证冲突", "Conflicting"),
            }.get(item["evidence_status"], t("value.unknown", lang))
            rows.append(f'<tr><td><a href="{e(link)}">{e(item["group_id"])}</a></td>'
                        f'<td>{_money(item["billed_minor"], lang)}</td>'
                        f'<td>{_money(item["expected_minor"], lang)}</td>'
                        f'<td>{_money(item["delta_minor"], lang, signed=True)}</td>'
                        f'<td>{e(comparison)} · {e(evidence)}</td>'
                        f'<td>{locator}</td><td>{e(item["reason"])}</td><td>{e(item["next_step"])}</td></tr>')
        pagination = []
        if offset:
            prev = max(offset - page_size, 0)
            pagination.append(f'<a href="{e(base)}/issues?priority={rank}&amp;offset={prev}#all-groups">'
                              f'{e(_ui(lang, "上一页", "Previous page"))}</a>')
        if view["next_offset"] is not None:
            pagination.append(f'<a href="{e(base)}/issues?priority={rank}&amp;offset={view["next_offset"]}#all-groups">'
                              f'{e(_ui(lang, "下一页", "Next page"))}</a>')
        case_issues = _rows_to_dicts(svc.db.conn.execute(
            "SELECT * FROM issues WHERE run_id=? AND group_id='__case__'",
            (run["run_id"],)).fetchall())
        ci_rows = "".join(f'<tr><td>{e(i["code"])}</td><td>{e(i["message"])}</td></tr>'
                          for i in case_issues)
        integrity = ('<span class=ok>' + te("integrity.complete", lang) + "</span>"
                     if view["amount_complete"] else
                     '<b class=warn>' + te("integrity.incomplete_freeze", lang) + "</b>")
        headers = "".join(f"<th>{e(_ui(lang, zh, en))}</th>" for zh, en in [
            ("核算组", "Group"), ("账单净额", "Bill net"), ("应计", "Expected"), ("原始差额", "Raw difference"),
            ("核算与凭证", "Comparison and evidence"), ("账单原始行", "Original bill lines"),
            ("原因", "Why"), ("下一步", "Next step"),
        ])
        all_title = _ui(lang, "全部待核组", "All groups to review")
        self._html(f'<h1>{te("issues.title", lang, run_id=run["run_id"])}</h1>\n'
                   f'{_summary_markup(view, lang)}'
                   f'<p>{t("issues.integrity_line", lang, state=integrity)}</p>\n'
                   f'{self._priority_markup(case_id, top, lang)}'
                   f'<h2 id="all-groups">{e(all_title)}（{view["priority_group_count"]}）</h2>'
                   f'<div class="table-scroll"><table><tr>{headers}</tr>{"".join(rows)}</table></div>'
                   f'<nav>{" ".join(pagination)}</nav>'
                   f'<h2>{te("issues.h2_case", lang)}</h2><table><tr>'
                   + _heads(("th.code", "th.message"), lang)
                   + f'</tr>{ci_rows}</table>')

    def _page_review(self, case_id: str, run_id: str, group_id: str) -> None:
        lang = self._lang()
        svc = STATE.service
        svc.get_case(case_id)
        run = svc.db.conn.execute(
            "SELECT 1 FROM runs WHERE run_id=? AND case_id=? AND workspace_id=?",
            (run_id, case_id, svc.workspace_id),
        ).fetchone()
        if run is None:
            raise NotFound("run not found in case")
        ev = svc.freight_get_evidence(run_id, group_id)
        result = ev["result"] or {}
        lines = "".join(
            f'<tr><td>{e(l["line_id"])}</td><td>{_money(l["amount_minor"], lang)}</td>'
            f'<td>{e(l["reversal_of"] or "")}</td>'
            f'<td>{e(location_text(l["locator"]))}</td><td>{e(l["weight_check"] or "—")}</td></tr>'
            for l in ev["bill_lines"])
        trip = ev["trip"] or {}
        receipts = ""
        if ev["group"]["charge_code"] == "TOLL":
            bill_receipts = []
            for receipt in ev["receipts"]:
                loc = e(location_text(receipt["locator"]))
                amount = (_money(receipt["amount_minor"], lang) if receipt["currency"] == "CNY"
                          else e(format_yuan(receipt["amount_minor"]) + f' {receipt["currency"]}'))
                bill_receipts.append(f'<li>{loc} · {amount} · {e(receipt["verified_status"] or "—")} '
                                     f'· {e(receipt["amount_basis"])}</li>')
            receipt_label = e(_ui(lang, "票据原始行", "Original receipt lines"))
            receipts = (f'<details open><summary>{receipt_label}</summary><ul>{"".join(bill_receipts)}</ul></details>'
                        if bill_receipts else f'<p>{receipt_label}　{te("value.unknown", lang)}</p>')
        decision = ev.get("decision") or {}
        csrf = e(STATE.sessions.get(self._session(), ""))
        decision_forms = ""
        for code, key in [("CONFIRMED_DIFFERENCE", "decision.CONFIRMED_DIFFERENCE"),
                          ("ACCEPTED_AS_BILLED", "decision.ACCEPTED_AS_BILLED"),
                          ("NEEDS_EVIDENCE", "decision.NEEDS_EVIDENCE"),
                          ("DISPUTED", "decision.DISPUTED")]:
            decision_forms += (f'<form method=post action="/admin/confirm-review/'
                               f'{e(_segment(case_id))}/{e(_segment(run_id))}/{e(_segment(group_id))}">'
                               f'<input type=hidden name=csrf value="{csrf}">'
                               f'<input type=hidden name=decision value="{e(code)}">'
                               f'{te("review.reason_label", lang)}<input name=reason size=40> '
                               f'<button>{te(key, lang)}</button></form>')
        expected = _money(result.get("expected_minor"), lang)
        delta = _money(result.get("delta_minor"), lang, signed=True)
        trace = "<br>".join(e(line) for line in ev["calculation_steps"])
        trace_title = e(_ui(lang, "原始计算记录（金额为分）", "Raw calculation trace (amounts in cents)"))
        rule = next(iter(ev["rules"]), {})
        self._html(f'<h1>{te("review.title", lang, group_id=group_id)}</h1>\n'
                   "<table style=width:100%><tr>\n"
                   f'<td style=vertical-align:top width=33%><h2>{te("review.h2_bill", lang)}</h2>'
                   "<table><tr>"
                   + _heads(("th.line",), lang) + f'<th>{e(_ui(lang, "账单金额", "Bill amount"))}</th>'
                   + _heads(("th.reversal_of", "th.locator", "th.weight_check"), lang)
                   + f'</tr>{lines}</table></td>\n'
                   f'<td style=vertical-align:top width=33%><h2>{te("review.h2_trip", lang)}</h2>\n'
                   f'<p>{e(trip.get("trip_id") or t("review.no_trip", lang))} '
                   f'{e(trip.get("route_id", ""))} {e(trip.get("vehicle_class", ""))}<br>'
                   f'{e(location_text(trip.get("locator")) or "—")}<br>\n'
                   f'{te("review.departed", lang)}{e(trip.get("departed_at") or "—")}　'
                   f'{te("review.status_label", lang)}{e(trip.get("execution_status") or "—")}</p>\n'
                   f'<p>{te("review.evidence_state", lang)}{e(ev["group"]["pod_state"])}；'
                   f'{te("review.events", lang)}'
                   f'{e(json.dumps(ev["group"]["event"], ensure_ascii=False))}</p>{receipts}</td>\n'
                   f'<td style=vertical-align:top width=33%><h2>{te("review.h2_rules", lang)}</h2>\n'
                   f'<p>{te("review.rule", lang)}'
                   f'{e(result.get("rule_ref") or t("review.rule_not_applied", lang))}<br>'
                   f'{e(location_text(rule.get("locator")) or "—")}</p>\n'
                   f'<details><summary>{trace_title}</summary>{trace or te("value.unknown", lang)}</details>'
                   f'<p>{t("review.amounts", lang, billed=_money(result.get("billed_minor"), lang), expected=expected, delta=delta)}</p></td></tr></table>\n'
                   f'<h2>{te("review.h2_decision", lang)}</h2>\n'
                   f'<p>{te("review.digest", lang)} '
                   f'<code>{e((result.get("result_digest") or "")[:24])}…</code>\n'
                   f'　{t("review.current", lang, decision=e(decision.get("decision") or t("review.no_decision", lang)), status=e(decision.get("status") or "—"))}</p>\n'
                   f'{decision_forms}\n'
                   f'<p class=warn>{te("review.note", lang)}</p>')

    def _page_versions(self, case_id: str) -> None:
        lang = self._lang()
        svc = STATE.service
        case = svc.get_case(case_id)
        runs = _rows_to_dicts(svc.db.conn.execute(
            "SELECT * FROM runs WHERE case_id=? ORDER BY rowid", (case_id,)).fetchall())
        rows = "".join(
            f'<tr><td>{e(r["run_id"])}</td><td>{e(r["status"])}</td>'
            f'<td>{e(r["supersedes_run_id"] or "—")}</td>'
            f'<td>{_money(summary.get("net_difference_minor") if summary.get("comparable_group_count") else None, lang)}</td>'
            f'<td>{t("integrity.complete", lang) if r["amount_complete"] else "<b class=warn>" + te("integrity.incomplete", lang) + "</b>"}</td></tr>'
            for r in runs for summary in [json.loads(r["summary"]) if r["summary"] else {}])
        latest = runs[-1] if runs else None
        freeze = ""
        export = ""
        if latest is not None:
            can_freeze = latest["amount_complete"] == 1 and case["status"] != "FROZEN"
            freeze = self._form(f"/admin/cases/{case_id}/freeze?run={latest['run_id']}",
                                t("versions.freeze", lang), disabled=not can_freeze)
            export_action = f"/admin/cases/{case_id}/prepare-export?run={latest['run_id']}"
            export = (self._form(export_action, _ui(lang, "准备内部完整工作簿", "Prepare full internal workbook"),
                                 fields={"projection": "INTERNAL_FULL"})
                      + self._form(export_action, _ui(lang, "准备承运商版", "Prepare carrier workbook"),
                                   fields={"projection": "CARRIER_REDACTED"}))
        exports = svc.exports.list_case_exports(svc.workspace_id, case_id)
        ex_rows = ""
        for x in exports:
            links = " ".join(
                f'<a href="/download/{e(x["export_id"])}/{e(a["name"])}">{e(a["name"])}</a>'
                for a in x["artifacts"])
            guidance = ""
            if handoff := x.get("handoff"):
                title = e(_ui(lang, "交给 WorkBuddy 月结专家", "Hand off to the WorkBuddy monthly expert"))
                open_label = e(_ui(lang, "下载完整 XLSX", "Download full XLSX"))
                copy_label = e(_ui(lang, "复制后发给月结专家", "Copy and send this prompt to the monthly expert"))
                workbook_url = f"/download/{x['export_id']}/{handoff['workbook_name']}"
                open_detail = " open" if x is exports[0] else ""
                guidance = (f'<details{open_detail}><summary>{title}</summary>'
                            f'<p><a href="{e(workbook_url)}">{open_label}</a> {e(handoff["workbook_name"])}</p>'
                            f'<p>{e(handoff["action"])}</p>'
                            f'<label>{copy_label}<br><textarea rows="4" readonly>{e(handoff["prompt"])}</textarea></label>'
                            '</details>')
            elif draft_step := x.get("draft_next_step"):
                guidance = f'<p>{e(_ui(lang, "草稿下一步", "Next step for this draft"))}　{e(draft_step)}</p>'
            ex_rows += (f'<tr id="{e(x["export_id"])}"><td>{e(x["export_id"])}</td><td>{e(x["status"])}</td>'
                        f'<td>{e(x["purpose"])}</td><td>{e(x["unresolved_group_count"])}</td>'
                        f'<td>{links}{guidance}</td></tr>')
        self._html(f'<h1>{te("versions.title", lang)}</h1>\n'
                   "<table><tr>"
                   + _heads(("th.run", "th.status", "th.supersedes"), lang)
                   + f'<th>{e(_ui(lang, "原始净差额", "Original net difference"))}</th>'
                   + _heads(("th.amount_integrity",), lang)
                   + f'</tr>{rows}</table>\n'
                   f'<p>{freeze} {export}</p>\n'
                   f'<h2>{te("versions.h2_exports", lang)}</h2><table><tr>'
                   + _heads(("th.export", "th.status", "th.purpose", "th.unresolved",
                             "th.files"), lang)
                   + f'</tr>{ex_rows}</table>\n'
                   f'<p class=warn>{te("versions.note", lang)}</p>')

    def _confirmation_details(self, req: dict, lang: str) -> str:
        payload = json.loads(req["payload"])
        if req["kind"] == "export":
            projection = (_ui(lang, "内部完整工作簿", "Full internal workbook")
                          if payload.get("projection") in ("internal", "INTERNAL_FULL")
                          else _ui(lang, "承运商版", "Carrier workbook"))
            mode = (_ui(lang, "草稿", "Draft") if payload.get("mode") == "DRAFT"
                    else _ui(lang, "已冻结", "Frozen"))
            return f'{e(projection)} · {e(mode)}'
        if req["kind"] != "mapping":
            return ""
        units = {"yuan": _ui(lang, "元", "yuan"), "minor": _ui(lang, "分", "cents")}
        fields = payload.get("fields") or {}
        unit_config = payload.get("amount_units") or {}
        ui_titles = [_ui(lang, "源列", "Source column"), _ui(lang, "标准字段", "Standard field"),
                     _ui(lang, "源金额单位", "Source amount unit")]
        titles = "".join(f"<th>{e(title)}</th>" for title in ui_titles)
        bindings = "".join(
            f'<tr><td>{e(source)}</td><td>{e(target)}</td><td>{e(units.get(unit_config.get(target), ""))}</td></tr>'
            for source, target in fields.items())
        labels = {
            "COLUMN_ADDED": ("新增源列", "Added source column"),
            "COLUMN_REMOVED": ("移除源列", "Removed source column"),
            "HEADER_ORDER_CHANGED": ("表头顺序变化", "Column order changed"),
            "FIELD_CHANGED": ("映射字段变化", "Field binding changed"),
            "AMOUNT_UNIT_CHANGED": ("金额单位变化", "Amount unit changed"),
            "MAPPING_TARGET_CONFLICT": ("多个源列映射到同一字段", "Conflicting field bindings"),
            "AMOUNT_BASIS_CHANGED": ("金额口径变化", "Amount basis changed"),
            "LEGACY_MAPPING_REVIEW": ("历史映射待复核", "Review older mapping"),
            "CURRENT_MAPPING_DIFFERS": ("将更新本期已确认映射", "Updates current confirmed mapping"),
        }
        changes = []
        for item in payload.get("confirmation_items", []):
            code = item.get("code") or item.get("kind") or ""
            label = _ui(lang, *labels.get(code, (code, code)))
            name = item.get("field") or item.get("column") or ", ".join(item.get("columns", ()))
            values = []
            for key in ("previous", "current"):
                value = item.get(key)
                if value is not None:
                    values.append(units.get(value, value) if isinstance(value, str) else
                                  json.dumps(value, ensure_ascii=False))
            changes.append(f'<li>{e(label)} {e(name)} {e(" → ".join(values))}</li>')
        source_case = payload.get("source_case_id")
        reuse = (f'<p>{e(_ui(lang, "上期映射来源", "Previous mapping source"))} {e(source_case)}</p>'
                 if source_case else "")
        return (f'<p>{e(payload.get("kind"))}</p>{reuse}'
                + (f'<table><tr>{titles}</tr>{bindings}</table>' if bindings else "")
                + (f'<ul>{"".join(changes)}</ul>' if changes else ""))

    def _page_confirmations(self) -> None:
        lang = self._lang()
        reqs = _rows_to_dicts(STATE.service.db.conn.execute(
            "SELECT * FROM confirmation_requests WHERE status='PENDING' AND workspace_id=?"
            " ORDER BY created_at DESC", (STATE.service.workspace_id,)).fetchall())
        rows = ""
        for r in reqs:
            action = f"/admin/confirmations/{r['id']}/confirm"
            rows += (f'<tr><td>{e(r["id"])}</td><td>{e(r["kind"])}</td><td>{e(r["case_id"])}</td>'
                     f'<td><code>{e((r["object_digest"] or "")[:16])}…</code></td>'
                     f'<td>{self._confirmation_details(r, lang)}</td>'
                     f'<td>{self._form(action, label=t("action.confirm", lang))}</td></tr>')
        self._html(f'<h1>{te("confirmations.title", lang)}</h1>\n'
                   "<table><tr>"
                   + _heads(("th.id", "th.type", "th.case", "th.object_digest"), lang)
                   + f'<th>{e(_ui(lang, "确认内容", "What you are confirming"))}</th>'
                   + _heads(("th.action",), lang)
                   + f'</tr>{rows}</table>\n'
                   f'<p>{te("confirmations.note", lang)}</p>')

    # ------------------------------------------------------------- POST
    def do_POST(self):
        lang = self._lang()
        if not self._check_origin():
            return self._html(f'<h1 class=warn>{te("error.origin", lang)}</h1>', 403)
        length = int(self.headers.get("Content-Length") or 0)
        form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()}
        path = urlparse(self.path).path
        if path == "/admin/login":
            if form.get("token") == STATE.password:
                session = secrets.token_urlsafe(24)
                STATE.sessions[session] = secrets.token_urlsafe(24)
                return self._redirect("/", {"Set-Cookie": f"fsession={session}; HttpOnly; SameSite=Strict; Path=/"})
            return self._login_page(t("login.error", lang))
        if self._session() is None:
            return self._redirect("/")
        if not self._csrf_ok(form):
            return self._html(f'<h1 class=warn>{te("error.csrf", lang)}</h1>', 403)
        m = [unquote(segment) for segment in path.split("/")]
        try:
            if len(m) == 5 and m[1] == "admin" and m[2] == "confirmations" and m[4] == "confirm":
                svc = STATE.service
                out = svc.admin_confirm(m[3])
                if export_id := out.get("export_id"):
                    row = svc.db.conn.execute(
                        "SELECT case_id FROM exports WHERE export_id=? AND workspace_id=?",
                        (export_id, svc.workspace_id),
                    ).fetchone()
                    if row is not None:
                        return self._redirect(f"/cases/{_segment(row['case_id'])}/versions#{_segment(export_id)}")
                return self._redirect("/admin/confirmations")
            if len(m) == 5 and m[1] == "admin" and m[2] == "cases" and m[4] == "freeze":
                qs = parse_qs(urlparse(self.path).query)
                freeze = STATE.service.admin_confirm_freeze(m[3], qs["run"][0])
                if not freeze["frozen"]:
                    return self._html(f'<h1 class=warn>{te("error.heading", lang)}</h1>'
                                      f'<p class=warn>{te("integrity.incomplete_freeze", lang)}</p>', 400)
                return self._redirect(f"/cases/{m[3]}/versions")
            if len(m) == 5 and m[1] == "admin" and m[2] == "cases" and m[4] == "prepare-export":
                qs = parse_qs(urlparse(self.path).query)
                STATE.service.freight_prepare_export(m[3], qs["run"][0],
                                                     t("export.purpose_local", lang),
                                                     projection=form.get("projection", "carrier"))
                return self._redirect("/admin/confirmations")
            if len(m) == 6 and m[1] == "admin" and m[2] == "confirm-review":
                _, _, _, case_id, run_id, group_id = m
                svc = STATE.service
                decision = form.get("decision")
                reason = form.get("reason") or t("review.reason_default", lang,
                                                 decision=decision)
                prep = svc.freight_prepare_review(case_id, run_id, group_id, decision, reason)
                svc.admin_confirm(prep["confirmation_id"])
                return self._redirect(f"/cases/{_segment(case_id)}/review/{_segment(run_id)}/{_segment(group_id)}")
            return self._html("<h1>404</h1>", 404)
        except FreightError as exc:
            return self._html(f'<h1 class=warn>{te("error.heading", lang)}</h1>'
                              f'<p class=warn>{e(exc.message)}</p>', 400)


def main() -> None:
    global STATE
    port = int(os.environ.get("FREIGHT_ADMIN_PORT", "8765"))
    STATE = AdminState(DEFAULT_ROOT)
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"admin page: http://127.0.0.1:{port}/  (local only)")
    server.serve_forever()


if __name__ == "__main__":
    main()
