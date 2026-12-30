"""
高等院校学生补考管理系统 - Streamlit Web 应用（单文件版，MySQL / TiDB Cloud）
依据《高等院校学生补考管理系统分析与设计案例（修订版）》系统设计重构：
技术栈 Streamlit + MySQL（TiDB Cloud）+ pymysql，数据库脚本见 makeup_exam.sql（库 bkxt，13 张表 + 2 个视图）。

功能模块（对应 PDF 各表单）：
  登录 login → 工作台(wh_yhxx)
  基本信息维护：院系 wh_yx / 班级 wh_bj / 学生 wh_xs / 课程 wh_kc /
                教室 wh_js / 补考时间 wh_kssj / 考试原因 wh_ksbz / 补考备注 wh_bkbz
  补考名单录入 ed_bkmd
  安排补考场次 arr_times（图20 自动安排场次）
  安排补考教室 arr_rooms（图21 自动安排教室）
  补考成绩录入 ed_bkcj
  补考安排查询 cx_bkap（班级安排/补考通知单/考场明细）
  补考成绩报告单/通知单 cx_cjbgd / cx_cjbzd（含不及格名单）
  场次统计 cx_cctj
  信息交换 wh_xiafa / wh_jwc_hebing（下发/合并上报）
  备份/恢复 wh_beifen / wh_huifu

启动：
  1) 在 TiDB Cloud（或本机 MySQL）执行 makeup_exam.sql 建库建表
  2) 修改下方 DB_CONFIG
  3) pip install -r requirements.txt
  4) streamlit run app.py
"""

import hashlib
import unicodedata
from contextlib import contextmanager

import pandas as pd
import pymysql
import streamlit as st

st.set_page_config(page_title="高等院校学生补考管理系统", layout="wide", page_icon="🎓")

# ============================================================
# 数据库连接配置（唯一需要改的地方）
# ============================================================
DB_CONFIG = {
    "host": "gateway01.ap-southeast-1.prod.alicloud.tidbcloud.com",                # 本机 MySQL
    "port": 4000,                       # 本机 MySQL 是 3306（TiDB 是 4000）
    "user": "at5v5eW4MA6gFDn.root",                     # 本机 MySQL 用户名
    "password": "h1ebtteugBY0DdZF",  # 本机 MySQL root 密码
    "database": "bkxt",                 # makeup_exam.sql 里 CREATE DATABASE bkxt
    "charset": "utf8mb4",
    "autocommit": True,
    "connect_timeout": 10,
}

DEMO_PASSWORD = "475091"                # 演示账号统一密码（与 makeup_exam.sql 中 sys_user.pwd_hash 对应）


# ============================================================
# 数据库访问层（pymysql）
# ============================================================

def get_connection():
    return pymysql.connect(**DB_CONFIG)


def check_connection():
    """测试数据库是否可连，返回 (ok, 错误信息)"""
    try:
        conn = get_connection()
        conn.close()
        return True, ""
    except Exception as exc:
        return False, str(exc)


def execute_query(sql, params=None, fetch=True):
    """执行 SQL：fetch=True 返回 DataFrame；fetch=False 返回影响行数。出错返回 None。"""
    conn = None
    try:
        conn = get_connection()
        with conn.cursor(pymysql.cursors.DictCursor) as cur:
            cur.execute(sql, params)
            if fetch:
                return pd.DataFrame(cur.fetchall())
            conn.commit()
            return cur.rowcount
    except Exception as exc:
        st.error(f"数据库执行失败：{exc}")
        return None
    finally:
        if conn is not None:
            conn.close()


def execute_many(sql, seq_params):
    """批量执行（INSERT / UPDATE），返回影响行数；出错返回 None。"""
    seq_params = list(seq_params or [])
    if not seq_params:
        return 0
    conn = None
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            cur.executemany(sql, seq_params)
            affected = cur.rowcount
        conn.commit()
        return affected if affected is not None else len(seq_params)
    except Exception as exc:
        st.error(f"数据库执行失败：{exc}")
        return None
    finally:
        if conn is not None:
            conn.close()


@contextmanager
def transaction():
    """事务上下文：正常提交，异常回滚"""
    conn = get_connection()
    try:
        conn.autocommit(False)
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        try:
            conn.autocommit(True)
        finally:
            conn.close()


# ============================================================
# 排考逻辑（原 scheduler 模块，已并入）
# ============================================================

CHEAT_FLAG = "02"  # 补考原因“考试作弊”：不参加正常补考，不排场次与教室


def build_course_groups(bk_stud):
    """把补考名单按课程聚合。

    返回 (course_groups, banned)
      course_groups: {kcmc: {"kcmc", "rs", "students": [xh...], "classes": {bjmc: 人数}}}
      banned: [(xh, kcmc)] 作弊学生名单
    """
    course_groups = {}
    banned = []
    if bk_stud is None or bk_stud.empty:
        return course_groups, banned
    for _, r in bk_stud.iterrows():
        xh = str(r["xh"])
        kcmc = str(r["kcmc"])
        bjmc = str(r["bjmc"])
        ksbz = str(r["ksbz"])
        if ksbz == CHEAT_FLAG:
            banned.append((xh, kcmc))
            continue
        g = course_groups.setdefault(
            kcmc, {"kcmc": kcmc, "rs": 0, "students": [], "classes": {}})
        g["rs"] += 1
        g["students"].append(xh)
        g["classes"][bjmc] = g["classes"].get(bjmc, 0) + 1
    return course_groups, banned


def assign_sessions(course_groups, times_list):
    """自动安排场次：同一课程统一场次，同一学生不同课程不撞场。

    返回 (bk_cour, times_rs, report)
      bk_cour : [{"kcmc","rs","cc"}]
      times_rs: {cc: 该场总人数}
      report  : {"courses_total","courses_scheduled","sessions_used","unassigned"}
    """
    cc_list = [str(t["cc"]) for t in times_list]
    used_students = {cc: set() for cc in cc_list}
    bk_cour = []
    times_rs = {cc: 0 for cc in cc_list}
    unassigned = []

    ordered = sorted(course_groups.values(), key=lambda g: (-g["rs"], g["kcmc"]))
    for g in ordered:
        placed = None
        for cc in cc_list:
            if used_students[cc] & set(g["students"]):
                continue
            placed = cc
            break
        if placed is None:
            unassigned.append(g["kcmc"])
            continue
        used_students[placed].update(g["students"])
        times_rs[placed] += g["rs"]
        bk_cour.append({"kcmc": g["kcmc"], "rs": g["rs"], "cc": placed})

    report = {
        "courses_total": len(ordered),
        "courses_scheduled": len(bk_cour),
        "sessions_used": len({c["cc"] for c in bk_cour}),
        "unassigned": unassigned,
    }
    return bk_cour, times_rs, report


def assign_rooms(course_groups, bk_cour_list, classrooms):
    """自动安排教室：同场次同教室累计人数不超过容纳人数的一半。

    返回 (bk_clas, roomszjk, issues)
      bk_clas : [{"bjmc","kcmc","rs","cc","jsbh"}]
      roomszjk: {cc: [{"jsbh","rs","rnrs"}]}
      issues  : 问题列表（为空表示成功）
    """
    issues = []
    bk_clas = []
    roomszjk = {}
    if classrooms is None or classrooms.empty:
        return bk_clas, roomszjk, ["没有可用教室，请先在“基本信息维护 → 教室”中维护教室信息"]

    rooms = sorted(
        [{"jsbh": str(r["jsbh"]), "rnrs": int(r["rnrs"])} for _, r in classrooms.iterrows()],
        key=lambda x: (x["rnrs"], x["jsbh"]),
    )
    occupancy = {}  # (cc, jsbh) -> 已占用人数

    for c in sorted(bk_cour_list, key=lambda x: (str(x["cc"]), str(x["kcmc"]))):
        kcmc = c["kcmc"]
        cc = str(c["cc"])
        g = course_groups.get(kcmc)
        if g is None:
            continue
        for bjmc, num in sorted(g["classes"].items(), key=lambda kv: (-kv[1], kv[0])):
            placed = None
            for room in rooms:
                limit = room["rnrs"] // 2          # 最多用一半座位
                key = (cc, room["jsbh"])
                used = occupancy.get(key, 0)
                if used + num <= limit:
                    placed = room["jsbh"]
                    occupancy[key] = used + num
                    break
            if placed is None:
                issues.append(
                    f"场次 {cc} 的班级「{bjmc}」（{kcmc}，{num} 人）没有可用教室，请增加教室或调整场次")
                continue
            bk_clas.append(
                {"bjmc": bjmc, "kcmc": kcmc, "rs": num, "cc": cc, "jsbh": placed})

    rnrs_map = {r["jsbh"]: r["rnrs"] for r in rooms}
    for (cc, jsbh), used in occupancy.items():
        roomszjk.setdefault(cc, []).append(
            {"jsbh": jsbh, "rs": used, "rnrs": rnrs_map.get(jsbh, 0)})
    for cc in roomszjk:
        roomszjk[cc].sort(key=lambda x: x["jsbh"])

    return bk_clas, roomszjk, issues


# ============================================================
# 通用工具
# ============================================================

def normalize_input(text):
    """去除首尾空白，并把全角数字/字母归一化为半角"""
    return unicodedata.normalize("NFKC", str(text or "")).strip()


def hash_pwd(text):
    return hashlib.sha256(normalize_input(text).encode("utf-8")).hexdigest()


def show_df(df, empty_msg="暂无数据"):
    if df is None:
        return
    if df.empty:
        st.info(empty_msg)
    else:
        st.dataframe(df, width="stretch", hide_index=True)


def one(sql, params=None, default=None):
    df = execute_query(sql, params)
    if df is None or df.empty:
        return default
    return df.iloc[0, 0]


def xn_xq_selector(key_prefix, c1=None, c2=None):
    """学年/学期选择器（对应 ed_bkmd 的 Spinner 学年号 + 学期选项组）"""
    cols = st.columns(2) if c1 is None else (c1, c2)
    xn_df = execute_query("SELECT DISTINCT xn FROM bk_stud ORDER BY xn DESC")
    xn_options = ["2004", "2005", "2006", "2007"]
    if xn_df is not None and not xn_df.empty:
        xn_options = sorted(set(xn_options) | set(xn_df["xn"].astype(str)), reverse=True)
    xn = cols[0].selectbox("学年（XN）", xn_options, key=f"{key_prefix}_xn")
    xq = cols[1].selectbox("学期（XQ）", [1, 2], format_func=lambda x: f"第{x}学期",
                           key=f"{key_prefix}_xq")
    return str(xn), int(xq)


def dept_scope(user):
    """返回院系数据范围：教务处/管理员返回 None（全校），院系/教研室返回本院 yxbh"""
    return None if user["role"] in ("管理员", "教务处") else (user.get("yxbh") or "")


# ============================================================
# 登录
# ============================================================

ROLE_MENUS = {
    "管理员": ["工作台", "基本信息维护", "补考名单录入", "安排补考场次", "安排补考教室",
             "补考成绩录入", "补考安排查询", "补考成绩报告单", "场次统计",
             "信息交换", "备份恢复", "系统设计说明"],
    "教务处": ["工作台", "基本信息维护", "补考名单录入", "安排补考场次", "安排补考教室",
             "补考成绩录入", "补考安排查询", "补考成绩报告单", "场次统计",
             "信息交换", "备份恢复", "系统设计说明"],
    "院系": ["工作台", "补考名单录入", "补考成绩录入", "补考安排查询",
           "补考成绩报告单", "场次统计", "系统设计说明"],
    "教研室": ["工作台", "补考成绩录入", "补考安排查询", "补考成绩报告单", "系统设计说明"],
}


def login_page():
    st.title("🎓 高等院校学生补考管理系统")
    st.caption("教务处 · 二级院系 · 教研室 协同工作平台")

    ok, msg = check_connection()
    if not ok:
        st.error(f"数据库连接失败：{msg}")
        st.info("请检查 app.py 顶部 DB_CONFIG 的 host / port / user / password / database 是否与 "
                "TiDB Cloud 一致，并确认已执行 makeup_exam.sql 建库建表。")
        return

    st.caption(f"当前连接：MySQL / {DB_CONFIG['host']}:{DB_CONFIG['port']} / 库 {DB_CONFIG['database']}")

    with st.form("login_form"):
        col1, col2 = st.columns(2)
        username = col1.text_input("用户名", value=st.session_state.get("prefill_user", ""))
        password = col2.text_input("密码", type="password",
                                   value=st.session_state.get("prefill_pwd", ""))
        if st.form_submit_button("登录", type="primary"):
            u = normalize_input(username)
            exists = execute_query("SELECT username FROM sys_user WHERE username=%s", (u,))
            if exists is None:
                st.error("查询用户失败：请确认已执行 makeup_exam.sql 建库建表")
            elif exists.empty:
                st.error(f"用户「{u}」不存在，请使用下方演示账号")
            else:
                df = execute_query(
                    "SELECT username, real_name, role, yxbh FROM sys_user "
                    "WHERE username=%s AND pwd_hash=%s",
                    (u, hash_pwd(password)),
                )
                if df is not None and not df.empty:
                    st.session_state.user = df.iloc[0].to_dict()
                    st.rerun()
                else:
                    st.error(f"密码错误：本系统演示密码是 {DEMO_PASSWORD}")

    with st.expander(f"演示账号（密码均为 {DEMO_PASSWORD}）"):
        demo_accounts = [
            ("admin", "系统管理员", "全部功能"),
            ("jwc", "王教务", "教务处：基本维护、排考、信息交换"),
            ("glxy", "陈院办", "管理学院（06）：名单、成绩、查询"),
            ("xxxy", "李院办", "信息学院（13）：名单、成绩、查询"),
            ("jys", "苏超然", "教研室：补考成绩录入"),
        ]
        st.table(pd.DataFrame(demo_accounts, columns=["用户名", "姓名", "权限"]))
        picked = st.selectbox("选择演示账号", [a[0] for a in demo_accounts], key="demo_pick")
        if st.button("一键填入账号密码"):
            st.session_state["prefill_user"] = picked
            st.session_state["prefill_pwd"] = DEMO_PASSWORD
            st.rerun()


# ============================================================
# 1. 工作台（wh_yhxx 显示用户信息 + 概览）
# ============================================================

def page_home(user):
    st.header("📊 工作台")
    dept = dept_scope(user)
    yxmc = one("SELECT yxmc FROM department WHERE yxbh=%s", (user.get("yxbh"),), "—")
    st.info(f"当前用户：{user['real_name']}（{user['role']}）   所属单位：{yxmc}（编号 {user.get('yxbh') or '—'}）")

    where = " WHERE 1=1 "
    params = []
    if dept:
        where += " AND bs.bjmc IN (SELECT bjmc FROM class_info WHERE yxbh=%s)"
        params.append(dept)

    kpis = [
        ("补考名单人次", f"SELECT COUNT(*) FROM bk_stud bs{where}", params),
        ("涉及课程", f"SELECT COUNT(DISTINCT kcmc) FROM bk_stud bs{where}", params),
        ("已排场次课程", "SELECT COUNT(*) FROM bk_cour", []),
        ("已排教室班级课", "SELECT COUNT(*) FROM bk_clas", []),
        ("成绩已录入", f"SELECT COUNT(*) FROM bk_stud bs{where} AND bs.bkcj IS NOT NULL", params),
        ("未通过人数", f"SELECT COUNT(*) FROM bk_stud bs{where} AND bs.bkcj < 60", params),
    ]
    cols = st.columns(3)
    for i, (label, sql, p) in enumerate(kpis):
        cols[i % 3].metric(label, one(sql, tuple(p), 0))

    st.divider()
    st.subheader("业务办理流程")
    st.markdown("补考名单录入 → 安排补考场次 → 安排补考教室 → 补考成绩录入 → 补考安排查询 / 成绩报告单 / 场次统计")


# ============================================================
# 2. 基本信息维护（仅教务处/管理员）
# ============================================================

def _crud(title, table, fields, labels, pk, pk_label):
    st.subheader(title)
    df = execute_query(f"SELECT * FROM {table} ORDER BY 1")
    show_df(df, f"暂无{title}数据")
    with st.expander(f"新增{title}"):
        with st.form(f"add_{table}"):
            values = [st.text_input(labels[i], key=f"add_{table}_{f}") for i, f in enumerate(fields)]
            if st.form_submit_button("保存"):
                if not all(str(v).strip() for v in values):
                    st.warning("请填写全部字段")
                else:
                    cols = ",".join(fields)
                    marks = ",".join(["%s"] * len(fields))
                    rows = execute_query(f"INSERT INTO {table} ({cols}) VALUES ({marks})",
                                         tuple(values), fetch=False)
                    if rows:
                        st.success(f"{title}添加成功")
                        st.rerun()
    with st.expander(f"删除{title}"):
        data = execute_query(f"SELECT * FROM {table} ORDER BY 1")
        if data is not None and not data.empty:
            labels2 = {f"{r[pk]} - {r[pk_label]}": r[pk] for _, r in data.iterrows()}
            chosen = st.selectbox(f"选择要删除的{title}", list(labels2), key=f"del_{table}")
            if st.button(f"删除{chosen}", key=f"delbtn_{table}"):
                rows = execute_query(f"DELETE FROM {table} WHERE {pk}=%s", (labels2[chosen],),
                                     fetch=False)
                if rows:
                    st.success("已删除")
                    st.rerun()


def page_basic(user):
    st.header("🏫 基本信息维护")
    tabs = st.tabs(["院系 wh_yx", "班级 wh_bj", "学生 wh_xs", "课程 wh_kc",
                    "教室 wh_js", "补考时间 wh_kssj", "考试原因 wh_ksbz", "补考备注 wh_bkbz"])
    with tabs[0]:
        _crud("院系信息", "department", ["yxbh", "yxmc"], ["院系编号", "院系名称"], "yxbh", "yxmc")
    with tabs[1]:
        _crud("班级信息", "class_info", ["yxbh", "bjmc"], ["系号", "班级名称"], "bjmc", "bjmc")
    with tabs[2]:
        _crud("学生信息", "student", ["xh", "xm", "bjmc"], ["学号", "姓名", "班级名称"], "xh", "xm")
    with tabs[3]:
        _crud("课程信息", "course", ["kcbh", "kcmc", "yxbh"], ["课程编号", "课程名称", "院系编号"], "kcbh", "kcmc")
    with tabs[4]:
        _crud("教室信息", "classroom", ["lh", "jsbh", "rnrs", "syzk"],
              ["楼号", "教室编号", "容纳人数", "使用状况"], "jsbh", "jsbh")
    with tabs[5]:
        st.subheader("补考时间信息（bk_times）")
        df = execute_query("SELECT * FROM bk_times ORDER BY cc")
        show_df(df)
        with st.form("add_times"):
            c1, c2, c3 = st.columns(3)
            cc = c1.text_input("场次（01~99）", key="tm_cc")
            kssj = c2.text_input("开始时间（YYYY-MM-DD HH:MM:SS）", key="tm_kssj")
            jssj = c3.text_input("结束时间（YYYY-MM-DD HH:MM:SS）", key="tm_jssj")
            if st.form_submit_button("保存场次"):
                if cc and kssj and jssj:
                    rows = execute_query("INSERT INTO bk_times (cc,kssj,jssj,rs) VALUES (%s,%s,%s,0)",
                                         (cc, kssj, jssj), fetch=False)
                    if rows:
                        st.success("场次添加成功")
                        st.rerun()
                else:
                    st.warning("请填写场次和起止时间")
    with tabs[6]:
        _crud("补考原因标志", "exam_flag", ["bzbh", "bzmc"], ["标志编号", "标志名称"], "bzbh", "bzmc")
    with tabs[7]:
        _crud("补考备注标志", "bk_flag", ["bzbh", "bzmc"], ["标志编号", "标志名称"], "bzbh", "bzmc")


# ============================================================
# 3. 补考名单录入（ed_bkmd）
# ============================================================

def page_md_entry(user):
    st.header("📝 补考名单录入（ed_bkmd）")
    st.caption("采集需补考学生的课程与补考原因（KSBZ），写入学生补考信息表 bk_stud")
    xn, xq = xn_xq_selector("md")

    dept = dept_scope(user)
    cls_sql = "SELECT bjmc FROM class_info"
    cls_params = []
    if dept:
        cls_sql += " WHERE yxbh=%s"
        cls_params.append(dept)
    cls_sql += " ORDER BY bjmc"
    classes = execute_query(cls_sql, tuple(cls_params))
    courses = execute_query("SELECT kcmc FROM course ORDER BY kcmc")
    flags = execute_query("SELECT bzbh, bzmc FROM exam_flag ORDER BY bzbh")

    if classes is None or classes.empty or courses is None or courses.empty:
        st.warning("请先在基本信息维护中维护班级与课程")
        return

    c1, c2, c3 = st.columns(3)
    bjmc = c1.selectbox("班级", list(classes["bjmc"]), key="md_bj")
    kcmc = c2.selectbox("课程", list(courses["kcmc"]), key="md_kc")
    flag_labels = {f"{r['bzbh']} {r['bzmc']}": r["bzbh"] for _, r in flags.iterrows()}
    ksbz = c3.selectbox("补考原因（KSBZ）", list(flag_labels), key="md_ksbz")

    students = execute_query("SELECT xh, xm FROM student WHERE bjmc=%s ORDER BY xh", (bjmc,))
    if students is not None and not students.empty:
        stu_labels = {f"{r['xh']} - {r['xm']}": r["xh"] for _, r in students.iterrows()}
        selected = st.multiselect("选择补考学生（学号 - 姓名）", list(stu_labels), key="md_stu")
        if st.button("确认录入补考名单", type="primary"):
            if not selected:
                st.warning("请选择至少一名学生")
            else:
                params = [(stu_labels[l], kcmc, bjmc, flag_labels[ksbz], str(xn), int(xq))
                          for l in selected]
                rows = execute_many(
                    "INSERT IGNORE INTO bk_stud (xh,kcmc,bjmc,ksbz,bkbz,xn,xq) "
                    "VALUES (%s,%s,%s,%s,'10',%s,%s)", params)
                if rows:
                    st.success(f"已录入 {rows} 条补考记录（重复自动跳过）")
                    st.rerun()

    st.divider()
    st.subheader("补考名单（bk_stud）")
    where = " WHERE 1=1 "
    params = []
    if dept:
        where += " AND bs.bjmc IN (SELECT bjmc FROM class_info WHERE yxbh=%s)"
        params.append(dept)
    df = execute_query(
        f"SELECT s.xh AS 学号, s.xm AS 姓名, bs.kcmc AS 课程名称, bs.bjmc AS 班级, "
        f"bs.ksbz AS 补考原因, ef.bzmc AS 原因名称, bs.bkbz AS 备注, bs.xn AS 学年, bs.xq AS 学期 "
        f"FROM bk_stud bs JOIN student s ON s.xh=bs.xh "
        f"LEFT JOIN exam_flag ef ON ef.bzbh=bs.ksbz{where} ORDER BY bs.xh, bs.kcmc",
        tuple(params))
    show_df(df, "尚无补考名单")


# ============================================================
# 4. 安排补考场次（arr_times，图20）
# ============================================================

def page_sessions(user):
    st.header("🗓️ 安排补考场次（arr_times）")
    st.caption("自动排场次：同一课程同一场次、同一学生不冲突、作弊学生不参加正常补考")

    times = execute_query("SELECT cc, kssj, jssj, rs FROM bk_times ORDER BY cc")
    if times is None or times.empty:
        st.warning("请先在基本信息维护 → 补考时间中设置场次")
        return

    bk_stud = execute_query("SELECT xh,kcmc,bjmc,ksbz FROM bk_stud")
    if bk_stud is None or bk_stud.empty:
        st.warning("暂无补考名单，请先录入")
        return

    course_groups, banned = build_course_groups(bk_stud)
    times_list = [{"cc": r["cc"], "kssj": r["kssj"], "jssj": r["jssj"]} for _, r in times.iterrows()]

    st.subheader("当前状态")
    c1, c2 = st.columns(2)
    c1.metric("待安排课程数", len(course_groups))
    c2.metric("可用场次数", len(times_list))
    if banned:
        st.info("作弊学生（补考原因 02）不参加正常补考：" + "；".join(f"{xh}-{kc}" for xh, kc in banned))

    if st.button("自动安排补考场次", type="primary"):
        bk_cour, times_rs, report = assign_sessions(course_groups, times_list)
        try:
            with transaction() as conn:
                cur = conn.cursor()
                cur.execute("DELETE FROM bk_cour")
                cur.executemany(
                    "INSERT INTO bk_cour (kcmc,rs,cc,bz) VALUES (%s,%s,%s,'0')",
                    [(c["kcmc"], c["rs"], c["cc"]) for c in bk_cour])
                for cc, rs in times_rs.items():
                    cur.execute("UPDATE bk_times SET rs=%s WHERE cc=%s", (rs, cc))
            st.success(f"已安排 {report['courses_scheduled']}/{report['courses_total']} 门课程，"
                       f"使用 {report['sessions_used']} 个场次")
            if report["unassigned"]:
                st.warning("场次不足，未能安排：" + "、".join(report["unassigned"]))
            st.rerun()
        except Exception as exc:
            st.error(f"保存失败，已回滚：{exc}")

    st.divider()
    st.subheader("已安排场次（bk_cour）")
    df = execute_query(
        "SELECT bc.kcmc AS 课程名称, bc.rs AS 人数, bc.cc AS 场次, "
        "bt.kssj AS 开始时间, bt.jssj AS 结束时间 "
        "FROM bk_cour bc JOIN bk_times bt ON bt.cc=bc.cc ORDER BY bc.cc, bc.kcmc")
    show_df(df, "尚未安排场次")

    if df is not None and not df.empty:
        st.subheader("手工调整场次")
        c1, c2 = st.columns(2)
        labels = {f"{r['课程名称']}（场次 {r['场次']}）": r["课程名称"] for _, r in df.iterrows()}
        chosen = c1.selectbox("选择课程", list(labels), key="adj_course")
        new_cc = c2.selectbox("调整到场次", [f"{r['cc']}" for _, r in times.iterrows()], key="adj_cc")
        if st.button("保存调整"):
            rows = execute_query("UPDATE bk_cour SET cc=%s WHERE kcmc=%s",
                                 (new_cc, labels[chosen]), fetch=False)
            if rows:
                st.success("已调整")
                st.rerun()


# ============================================================
# 5. 安排补考教室（arr_rooms，图21）
# ============================================================

def page_rooms(user):
    st.header("🏫 安排补考教室（arr_rooms）")
    st.caption("自动排教室：同一场次同一教室累计人数不超过容纳人数的一半")

    bk_cour = execute_query("SELECT kcmc, rs, cc FROM bk_cour ORDER BY cc")
    if bk_cour is None or bk_cour.empty:
        st.warning("请先完成安排补考场次")
        return
    bk_stud = execute_query("SELECT xh,kcmc,bjmc,ksbz FROM bk_stud")
    classrooms = execute_query("SELECT jsbh, rnrs, lh FROM classroom ORDER BY rnrs")

    course_groups, _ = build_course_groups(bk_stud)
    bk_cour_list = [{"kcmc": r["kcmc"], "rs": r["rs"], "cc": r["cc"], "bz": "0"}
                    for _, r in bk_cour.iterrows()]

    if st.button("自动安排补考教室", type="primary"):
        bk_clas, roomszjk, issues = assign_rooms(course_groups, bk_cour_list, classrooms)
        if issues:
            for i in issues:
                st.error(i)
        else:
            try:
                with transaction() as conn:
                    cur = conn.cursor()
                    cur.execute("DELETE FROM bk_clas")
                    cur.executemany(
                        "INSERT INTO bk_clas (bjmc,kcmc,rs,cc,jsbh) VALUES (%s,%s,%s,%s,%s)",
                        [(c["bjmc"], c["kcmc"], c["rs"], c["cc"], c["jsbh"]) for c in bk_clas])
                    cur.execute("UPDATE bk_cour SET bz='1'")
                st.session_state["roomszjk"] = roomszjk
                st.success(f"已安排 {len(bk_clas)} 条班级补考教室记录")
                st.rerun()
            except Exception as exc:
                st.error(f"保存失败，已回滚：{exc}")

    st.divider()
    st.subheader("教室安排（bk_clas）")
    df = execute_query(
        "SELECT bc.cc AS 场次, bc.bjmc AS 班级名称, bc.kcmc AS 课程名称, bc.rs AS 人数, "
        "bc.jsbh AS 教室, cr.rnrs AS 容量, (cr.rnrs/2) AS 上限 "
        "FROM bk_clas bc JOIN classroom cr ON cr.jsbh=bc.jsbh ORDER BY bc.cc, bc.jsbh, bc.kcmc")
    show_df(df, "尚未安排教室")

    st.subheader("教室汇总（过渡表 roomszjk，按场次预览）")
    roomszjk = st.session_state.get("roomszjk")
    if roomszjk:
        cc_sel = st.selectbox("选择场次", sorted(roomszjk), key="rz_cc")
        show_df(pd.DataFrame(roomszjk[cc_sel]).rename(
            columns={"jsbh": "教室编号", "rs": "补考人数", "rnrs": "容纳人数"}), "该场次无安排")

    if df is not None and not df.empty:
        st.subheader("手工调整教室")
        c1, c2 = st.columns(2)
        labels = {f"{r['场次']}场 {r['班级名称']}-{r['课程名称']}（{r['教室']}）":
                  (r["场次"], r["班级名称"], r["课程名称"]) for _, r in df.iterrows()}
        chosen = c1.selectbox("选择记录", list(labels), key="adj_room_row")
        rooms = execute_query("SELECT jsbh FROM classroom ORDER BY jsbh")
        new_js = c2.selectbox("调整到教室", list(rooms["jsbh"]), key="adj_room")
        if st.button("保存教室调整"):
            cc, bjmc, kcmc = labels[chosen]
            rows = execute_query("UPDATE bk_clas SET jsbh=%s WHERE cc=%s AND bjmc=%s AND kcmc=%s",
                                 (new_js, cc, bjmc, kcmc), fetch=False)
            if rows:
                st.success("已调整")
                st.rerun()


# ============================================================
# 6. 补考成绩录入（ed_bkcj）
# ============================================================

def page_score(user):
    st.header("📊 补考成绩录入（ed_bkcj）")
    st.caption("设置补考成绩（BKCJ，≥60 为通过）与补考备注（BKBZ）")
    xn, xq = xn_xq_selector("sc")

    courses = execute_query("SELECT DISTINCT kcmc FROM bk_stud ORDER BY kcmc")
    if courses is None or courses.empty:
        st.warning("暂无补考名单")
        return
    kcmc = st.selectbox("补考课程", list(courses["kcmc"]), key="sc_kc")

    students = execute_query(
        "SELECT bs.xh AS 学号, s.xm AS 姓名, bs.bjmc AS 班级, bs.bkcj AS 补考成绩, "
        "bs.bkbz AS 备注代码, bf.bzmc AS 备注名称 "
        "FROM bk_stud bs JOIN student s ON s.xh=bs.xh "
        "LEFT JOIN bk_flag bf ON bf.bzbh=bs.bkbz "
        "WHERE bs.kcmc=%s AND bs.xn=%s AND bs.xq=%s ORDER BY bs.bjmc, bs.xh",
        (kcmc, xn, xq))

    if students is None or students.empty:
        st.info("该课程该学年学期暂无补考学生")
        return

    flags = execute_query("SELECT bzbh, bzmc FROM bk_flag ORDER BY bzbh")
    flag_map = {r["bzmc"]: r["bzbh"] for _, r in flags.iterrows()}
    bkbz_cur = {r["bzbh"]: r["bzmc"] for _, r in flags.iterrows()}

    editor_df = students.copy()
    editor_df["备注"] = [bkbz_cur.get(str(r["备注代码"]), "正常") for _, r in students.iterrows()]
    edited = st.data_editor(
        editor_df[["学号", "姓名", "班级", "补考成绩", "备注"]],
        column_config={
            "补考成绩": st.column_config.NumberColumn("补考成绩", min_value=0, max_value=100, step=1),
            "备注": st.column_config.SelectboxColumn("补考备注", options=list(flag_map.keys())),
        },
        num_rows="disabled",
        key="score_editor",
        width="stretch",
    )
    if st.button("保存补考成绩", type="primary"):
        params = []
        for _, r in edited.iterrows():
            if pd.isna(r["补考成绩"]):
                continue
            params.append((int(r["补考成绩"]), flag_map.get(r["备注"], "10"), r["学号"], kcmc))
        if not params:
            st.warning("请至少填写一条补考成绩")
        else:
            rows = execute_many(
                "UPDATE bk_stud SET bkcj=%s, bkbz=%s WHERE xh=%s AND kcmc=%s", params)
            if rows is not None:
                st.success(f"已保存 {len(params)} 条补考成绩")
                st.rerun()


# ============================================================
# 7. 补考安排查询（cx_bkap）
# ============================================================

def page_query_ap(user):
    st.header("🔍 补考安排查询（cx_bkap）")
    dept = dept_scope(user)

    c1, c2, c3 = st.columns(3)
    depts = execute_query("SELECT yxbh, yxmc FROM department WHERE yxbh<>'00' ORDER BY yxbh")
    dept_choice = c1.selectbox("院系", ["全部"] + [f"{r['yxbh']} {r['yxmc']}" for _, r in depts.iterrows()],
                               key="qa_dept")
    classes = execute_query("SELECT bjmc FROM class_info ORDER BY bjmc")
    klass = c2.selectbox("班级", ["全部"] + list(classes["bjmc"]), key="qa_bj")
    keyword = c3.text_input("学号或姓名", key="qa_kw")

    where = " WHERE 1=1 "
    params = []
    if dept_choice != "全部":
        where += " AND v.bjmc IN (SELECT bjmc FROM class_info WHERE yxbh=%s)"
        params.append(dept_choice.split()[0])
    elif dept:
        where += " AND v.bjmc IN (SELECT bjmc FROM class_info WHERE yxbh=%s)"
        params.append(dept)
    if klass != "全部":
        where += " AND v.bjmc=%s"
        params.append(klass)
    if keyword.strip():
        where += " AND (v.xh LIKE %s OR v.xm LIKE %s)"
        params += [f"%{keyword.strip()}%", f"%{keyword.strip()}%"]

    base = ("SELECT v.xh, v.xm, v.kcmc, v.ksyymc, v.cc, v.kssj, v.jssj, v.jsbh, v.bjmc "
            "FROM v_bkap v")

    tab1, tab2, tab3 = st.tabs(["班级补考安排", "补考通知单", "考场明细"])
    with tab1:
        df = execute_query(
            base + where + " ORDER BY v.bjmc, v.kcmc, v.xh", tuple(params))
        if df is not None and not df.empty:
            df.columns = ["学号", "姓名", "课程名称", "补考原因", "场次", "开始时间", "结束时间", "教室", "班级名称"]
            df["教室"] = df["教室"].fillna("禁考（不安排）")
            show_df(df)
        else:
            st.info("无记录")
    with tab2:
        df = execute_query(
            base + where + " ORDER BY v.xh, v.kcmc", tuple(params))
        if df is not None and not df.empty:
            df.columns = ["学号", "姓名", "课程名称", "补考原因", "场次", "开始时间", "结束时间", "教室", "班级名称"]
            df["教室"] = df["教室"].fillna("禁考（不安排）")
            # 通知单预览
            stu = st.selectbox("选择学生查看通知单",
                               [f"{r['学号']} - {r['姓名']}" for _, r in df.iterrows()],
                               key="tzd_stu")
            xh = stu.split(" - ")[0]
            mine = df[df["学号"] == xh]
            name = mine.iloc[0]["姓名"]
            st.info(f"{name}同学，你有如下课程考试不及格，请携带学生证和本补考通知单按下表指定的时间地点参加补考。")
            st.table(mine[["课程名称", "补考原因", "开始时间", "结束时间", "教室"]])
            st.download_button("导出补考通知单 CSV",
                               data=df.to_csv(index=False).encode("utf-8-sig"),
                               file_name="补考通知单.csv", mime="text/csv")
        else:
            st.info("无记录")
    with tab3:
        df = execute_query(
            base + where + " ORDER BY v.cc, v.jsbh, v.kcmc", tuple(params))
        if df is not None and not df.empty:
            df.columns = ["学号", "姓名", "课程名称", "补考原因", "场次", "开始时间", "结束时间", "教室", "班级名称"]
            df["教室"] = df["教室"].fillna("禁考（不安排）")
            show_df(df)
            st.download_button("导出考场明细 CSV",
                               data=df.to_csv(index=False).encode("utf-8-sig"),
                               file_name="考场明细.csv", mime="text/csv")
        else:
            st.info("无记录")


# ============================================================
# 8. 补考成绩报告单 / 通知单（cx_cjbgd / cx_cjbzd）
# ============================================================

def page_report(user):
    st.header("📄 补考成绩报告单 / 不及格名单（cx_cjbgd / cx_cjbzd）")
    dept = dept_scope(user)

    c1, c2 = st.columns(2)
    classes = execute_query("SELECT bjmc FROM class_info ORDER BY bjmc")
    klass = c1.selectbox("班级", ["全部"] + list(classes["bjmc"]), key="rep_bj")
    courses = execute_query("SELECT kcmc FROM course ORDER BY kcmc")
    course = c2.selectbox("课程", ["全部"] + list(courses["kcmc"]), key="rep_kc")

    where = " WHERE 1=1 "
    params = []
    if klass != "全部":
        where += " AND v.bjmc=%s"
        params.append(klass)
    elif dept:
        where += " AND v.bjmc IN (SELECT bjmc FROM class_info WHERE yxbh=%s)"
        params.append(dept)
    if course != "全部":
        where += " AND v.kcmc=%s"
        params.append(course)

    sql = ("SELECT v.xh, v.xm, v.kcmc, v.bjmc, v.bkcj, v.ksyymc, v.bkbzmc "
           "FROM v_cjbgd v") + where + " ORDER BY v.bjmc, v.xh, v.kcmc"
    df = execute_query(sql, tuple(params))
    if df is not None and not df.empty:
        df.columns = ["学号", "姓名", "课程名称", "班级名称", "补考成绩", "补考原因", "补考备注"]
        df["是否通过"] = df["补考成绩"].apply(
            lambda x: "未录入" if pd.isna(x) else ("通过" if x >= 60 else "未通过"))
        show_df(df)
        c1, c2 = st.columns(2)
        c1.download_button("导出成绩报告单 CSV",
                           data=df.to_csv(index=False).encode("utf-8-sig"),
                           file_name="补考成绩报告单.csv", mime="text/csv")
        fail = df[(df["补考成绩"].notna()) & (df["补考成绩"] < 60)]
        st.subheader("补考不及格学生名单（表31）")
        if fail.empty:
            st.info("暂无补考不及格学生")
        else:
            show_df(fail)
            c2.download_button("导出不及格名单 CSV",
                               data=fail.to_csv(index=False).encode("utf-8-sig"),
                               file_name="补考不及格学生名单.csv", mime="text/csv")
    else:
        st.info("无记录")


# ============================================================
# 9. 场次统计（cx_cctj）
# ============================================================

def page_sess_stat(user):
    st.header("📈 场次统计（cx_cctj，供准备试题参考）")
    df = execute_query(
        "SELECT bc.cc AS 场次, bt.kssj AS 开始时间, bt.jssj AS 结束时间, "
        "bc.bjmc AS 班级名称, bc.kcmc AS 课程名称, bc.rs AS 人数, d.yxmc AS 院系名称 "
        "FROM bk_clas bc "
        "JOIN bk_times bt ON bt.cc=bc.cc "
        "JOIN class_info c ON c.bjmc=bc.bjmc "
        "JOIN department d ON d.yxbh=c.yxbh "
        "ORDER BY bc.cc, bc.bjmc, bc.kcmc")
    show_df(df, "暂无场次安排")

    if df is not None and not df.empty:
        st.subheader("各场次总人数")
        agg = df.groupby("场次")["人数"].sum().reset_index()
        st.bar_chart(agg.set_index("场次")["人数"], width="stretch")
        st.download_button("导出场次统计 CSV",
                           data=df.to_csv(index=False).encode("utf-8-sig"),
                           file_name="场次统计.csv", mime="text/csv")


# ============================================================
# 10. 信息交换（wh_xiafa 下发 / wh_jwc_hebing 合并上报）
# ============================================================

def page_exchange(user):
    st.header("🔄 信息交换")
    if user["role"] not in ("管理员", "教务处"):
        st.info("仅教务处可进行信息交换")
        return

    tab1, tab2 = st.tabs(["下发信息（wh_xiafa）", "合并上报（wh_jwc_hebing）"])
    with tab1:
        st.subheader("按院系生成下发数据")
        depts = execute_query("SELECT yxbh, yxmc FROM department WHERE yxbh<>'00' ORDER BY yxbh")
        labels = {f"{r['yxbh']} {r['yxmc']}": r["yxbh"] for _, r in depts.iterrows()}
        chosen = st.selectbox("选择院系", list(labels), key="xf_dept")
        df = execute_query(
            "SELECT v.xh, v.xm, v.kcmc, v.ksyymc, v.cc, v.kssj, v.jssj, v.jsbh, v.bjmc "
            "FROM v_bkap v WHERE v.bjmc IN (SELECT bjmc FROM class_info WHERE yxbh=%s) "
            "ORDER BY v.bjmc, v.kcmc, v.xh", (labels[chosen],))
        if df is not None and not df.empty:
            df.columns = ["学号", "姓名", "课程名称", "补考原因", "场次", "开始时间", "结束时间", "教室", "班级名称"]
            df["教室"] = df["教室"].fillna("禁考（不安排）")
            show_df(df)
            st.download_button("生成下发数据 CSV",
                               data=df.to_csv(index=False).encode("utf-8-sig"),
                               file_name=f"下发数据_{labels[chosen]}.csv", mime="text/csv")
        else:
            st.info("该院系暂无下发数据")
    with tab2:
        st.subheader("合并院系上报数据")
        st.caption("Web 集中式架构下各院系直接写入 bk_stud，此页用于从 CSV 批量合并补考名单。")
        st.code("CSV 列：xh,kcmc,bjmc,ksbz,bkbz,xn,xq", language=None)
        upload = st.file_uploader("上传补考名单 CSV", type="csv", key="hb_csv")
        if upload is not None:
            df = pd.read_csv(upload, dtype=str)
            st.dataframe(df.head(20), width="stretch", hide_index=True)
            if st.button("合并到 bk_stud"):
                params = [(r["xh"], r["kcmc"], r["bjmc"], r.get("ksbz", "00"),
                           r.get("bkbz", "10"), r.get("xn", "2004"), r.get("xq", "2"))
                          for _, r in df.iterrows()]
                rows = execute_many(
                    "INSERT IGNORE INTO bk_stud (xh,kcmc,bjmc,ksbz,bkbz,xn,xq) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s)", params)
                if rows is not None:
                    st.success(f"已合并 {rows} 条记录")


# ============================================================
# 11. 备份 / 恢复（wh_beifen / wh_huifu）
# ============================================================

def page_backup(user):
    st.header("💾 备份 / 恢复")
    if user["role"] not in ("管理员", "教务处"):
        st.info("仅教务处可进行备份恢复")
        return

    st.subheader("备份（wh_beifen）")
    st.code("mysqldump -h <Host> -P 4000 -u <User> -p --ssl-mode=REQUIRED bkxt > bkxt_backup.sql",
            language="bash")
    st.caption("在命令行执行上述命令可导出整库（TiDB Cloud 也支持控制台 Import / Export）；也可用下方按钮逐表导出 CSV。")
    for table in ["department", "class_info", "student", "course", "classroom",
                  "exam_flag", "bk_flag", "bk_stud", "bk_clas", "bk_cour", "bk_times"]:
        df = execute_query(f"SELECT * FROM {table}")
        if df is not None and not df.empty:
            st.download_button(f"导出 {table} CSV",
                               data=df.to_csv(index=False).encode("utf-8-sig"),
                               file_name=f"{table}.csv", mime="text/csv",
                               key=f"bk_{table}")

    st.subheader("恢复（wh_huifu）")
    st.code("mysql -h <Host> -P 4000 -u <User> -p bkxt < bkxt_backup.sql", language="bash")
    st.caption("恢复前请确认备份文件完整，恢复会覆盖现有数据，务必谨慎。")


# ============================================================
# 12. 系统设计说明
# ============================================================

def page_design(user):
    st.header("📐 系统设计说明（对应案例文档）")
    st.subheader("1. 系统边界")
    st.markdown("- **输入边界**：学生成绩报告单、教室资源情况明细表、其他补考申请")
    st.markdown("- **输出边界**：补考学生明细表、考场安排明细表、补考通知单、补考成绩报告单、补考不及格名单、查询响应")

    st.subheader("2. 数据库 12 表映射（表32～44，.DBF → MySQL）")
    show_df(pd.DataFrame([
        ["STUDENT.DBF", "student", "学生信息表", "xh,xm,bjmc"],
        ["DEPARTMENT.DBF", "department", "院系信息表", "yxbh,yxmc"],
        ["CLASS.DBF", "class_info", "班级信息表", "yxbh,bjmc"],
        ["COURSE.DBF", "course", "课程信息表", "kcbh,kcmc,yxbh"],
        ["CLASSROOM.DBF", "classroom", "教室信息表", "lh,jsbh,rnrs,syzk"],
        ["ROOMSZJK.DBF", "roomszjk", "教室信息过渡表", "jsbh,rs,rnrs"],
        ["EXAM_FLAG.DBF", "exam_flag", "补考原因信息表", "bzbh,bzmc（00~06）"],
        ["BK_FLAG.DBF", "bk_flag", "补考备注信息表", "bzbh,bzmc（10~13）"],
        ["BK_STUD.DBF", "bk_stud", "学生补考信息表", "xh,kcmc,bjmc,bkcj,ksbz,bkbz,xn,xq"],
        ["BK_CLAS.DBF", "bk_clas", "班级补考信息表", "bjmc,kcmc,rs,cc,jsbh"],
        ["BK_COUR.DBF", "bk_cour", "课程补考信息表", "kcmc,rs,cc,bz"],
        ["BK_TIMES.DBF", "bk_times", "补考场次信息表", "cc,kssj,jssj,rs"],
    ], columns=["原 .DBF", "MySQL 表", "作用", "主要字段"]))

    st.subheader("3. 代码设计（表23～25）")
    show_df(pd.DataFrame([
        ["补考原因", "EXAM_FLAG", "00考试不及格 01考试请假 02考试作弊 03考试旷考 04重修补考 05毕业前补考 06结业后补考"],
        ["补考备注", "BK_FLAG", "10正常 11补考请假 12补考作弊 13考试旷考"],
        ["部门编码", "department", "00教务处 + 01~15二级院系"],
        ["课程编码", "course.kcbh", "七位三级：院系2位+教研室2位+顺序3位"],
        ["学号", "student.xh", "十位：入学年4位+院系2位+层次1位+顺序3位"],
        ["场次代码", "bk_times.cc", "两位 01~99"],
    ], columns=["代码", "位置", "说明"]))

    st.subheader("4. 功能模块 → Streamlit 页面映射")
    show_df(pd.DataFrame([
        ["登录 login", "登录页"],
        ["显示用户信息 wh_yhxx", "工作台"],
        ["基本信息维护 wh_yx/wh_bj/wh_xs/wh_kc/wh_js/wh_kssj/wh_ksbz/wh_bkbz", "基本信息维护"],
        ["补考名单录入 ed_bkmd", "补考名单录入"],
        ["安排补考场次 arr_times（图20）", "安排补考场次"],
        ["安排补考地点 arr_rooms（图21）", "安排补考教室"],
        ["补考成绩录入 ed_bkcj", "补考成绩录入"],
        ["补考安排查询 cx_bkap", "补考安排查询"],
        ["补考成绩报告单 cx_cjbgd / 通知单 cx_cjbzd", "补考成绩报告单"],
        ["场次统计 cx_cctj", "场次统计"],
        ["信息交换 wh_xiafa / wh_jwc_hebing", "信息交换"],
        ["备份/恢复 wh_beifen / wh_huifu", "备份恢复"],
    ], columns=["原表单", "本系统页面"]))


# ============================================================
# 主流程
# ============================================================

if "user" not in st.session_state:
    st.session_state.user = None

if st.session_state.user is None:
    login_page()
    st.stop()

user = st.session_state.user
st.sidebar.success(f"当前用户：{user['real_name']}（{user['role']}）")
if st.sidebar.button("退出登录"):
    st.session_state.user = None
    st.session_state.pop("roomszjk", None)
    st.rerun()

menus = ROLE_MENUS.get(user["role"], ["工作台", "系统设计说明"])
menu = st.sidebar.radio("选择功能", menus)

pages = {
    "工作台": page_home,
    "基本信息维护": page_basic,
    "补考名单录入": page_md_entry,
    "安排补考场次": page_sessions,
    "安排补考教室": page_rooms,
    "补考成绩录入": page_score,
    "补考安排查询": page_query_ap,
    "补考成绩报告单": page_report,
    "场次统计": page_sess_stat,
    "信息交换": page_exchange,
    "备份恢复": page_backup,
    "系统设计说明": page_design,
}
pages[menu](user)

st.divider()
st.caption("📌 版权属于「西瓜西瓜」学习小组。")
