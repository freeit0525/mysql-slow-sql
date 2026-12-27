#!/usr/bin/env python3
"""只读采集 MySQL / PostgreSQL 慢 SQL 诊断上下文（DDL / 预估行数 / EXPLAIN JSON）。

连接配置解析优先级:
    1. 环境变量：MySQL 用 MYSQL_RO_HOST/PORT/USER/PASS/DB，PostgreSQL 用 PG_RO_HOST/PORT/USER/PASS/DB
    2. --config 指定的配置文件
    3. 项目内自动发现的数据库配置（.env / application.yml / application.properties / config.json 等）

用法:
    python inspect_sql.py "<SELECT/WITH 查询>" [table1,table2]
        [--config PATH] [--profile dev] [--project PATH] [--dialect auto|mysql|postgres]
"""
import argparse
import json
import os
import re
import sys

PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z0-9_.\-]+)(?::([^}]*))?\}")
URL_RE = re.compile(
    r"^(?:jdbc:)?(mysql|postgresql|postgres)://(?:([^:@/?]+)(?::([^@/?]*))?@)?([^:/?]+)(?::(\d+))?/([^?]+)"
)
PROD_PROFILES = {"prod", "production", "online", "prd"}
CONFIG_FILE_NAMES = (
    ".env",
    ".env.local",
    ".env.dev",
    "application.properties",
    "application.yml",
    "application.yaml",
    "config.json",
    "database.json",
)
RO_ENV = {
    "mysql": ("MYSQL_RO_HOST", "MYSQL_RO_PORT", "MYSQL_RO_USER", "MYSQL_RO_PASS", "MYSQL_RO_DB", "3306"),
    "postgres": ("PG_RO_HOST", "PG_RO_PORT", "PG_RO_USER", "PG_RO_PASS", "PG_RO_DB", "5432"),
}
PG_MARKERS = ("postgres", "pg_ro_", "pg_host", "pg_port", "pg_user", "pg_pass", "pg_db",
              "pghost", "pgport", "pguser", "pgpassword", "pgdatabase")


def resolve_placeholders(value):
    if value is None:
        return None

    def repl(match):
        name, default = match.group(1), match.group(2)
        if name in os.environ:
            return os.environ[name]
        return default or ""

    return PLACEHOLDER_RE.sub(repl, str(value))


def parse_db_url(url):
    match = URL_RE.match(url.strip())
    if not match:
        return {}
    scheme, user, password, host, port, database = match.groups()
    result = {
        "dialect": "mysql" if scheme.lower() == "mysql" else "postgres",
        "host": host,
        "database": database,
    }
    if port:
        result["port"] = port
    if user:
        result["user"] = user
    if password is not None:
        result["password"] = password
    return result


def load_dotenv(path):
    data = {}
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[len("export "):]
            key, _, val = line.partition("=")
            data[key.strip()] = val.strip().strip("'\"")
    return data


def load_properties(path):
    data = {}
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or line.startswith("!") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            data[key.strip()] = val.strip()
    return data


def load_yaml_flat(path):
    """把常见的 Spring Boot YAML 配置拍平成 key -> value。"""
    data = {}
    stack = []
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.rstrip()
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or stripped.startswith("- "):
                continue
            if stripped in ("---", "..."):
                continue
            if " #" in stripped:
                stripped = stripped.split(" #", 1)[0].rstrip()
            if ":" not in stripped:
                continue
            indent = len(line) - len(line.lstrip())
            key, _, val = stripped.partition(":")
            key = key.strip().strip("'\"")
            val = val.strip().strip("'\"")
            while stack and stack[-1][0] >= indent:
                stack.pop()
            prefix = ".".join(k for _, k in stack)
            full = f"{prefix}.{key}" if prefix else key
            if val:
                data[full] = val
            else:
                stack.append((indent, key))
    return data


def load_json_flat(path):
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    data = {}

    def walk(obj, prefix=""):
        if not isinstance(obj, dict):
            return
        for key, val in obj.items():
            full = f"{prefix}.{key}" if prefix else key
            if isinstance(val, dict):
                walk(val, full)
            elif isinstance(val, list) or val is None:
                continue
            else:
                data[full] = str(val)

    walk(raw)
    return data


def load_mapping(path):
    name = os.path.basename(path).lower()
    ext = os.path.splitext(path)[1].lower()
    if name == ".env" or name.startswith(".env."):
        return load_dotenv(path)
    if ext == ".properties":
        return load_properties(path)
    if ext in (".yml", ".yaml"):
        return load_yaml_flat(path)
    if ext == ".json":
        return load_json_flat(path)
    return {}


URL_KEYS = [
    "spring.datasource.url",
    "spring.datasource.jdbc-url",
    "spring_datasource_url",
    "spring_datasource_jdbc_url",
    "datasource.url",
    "datasource.jdbc-url",
    "mysql.url",
    "postgres.url",
    "postgresql.url",
    "database.url",
    "db.url",
    "jdbc.url",
    "database_url",
    "mysql_url",
    "db_url",
]

FIELD_KEYS = {
    "host": [
        "spring.datasource.host", "datasource.host",
        "mysql.host", "mysql_ro_host", "mysql_host", "db_host", "database.host", "db.host",
        "postgres.host", "postgresql.host", "pg.host",
        "postgres_host", "postgresql_host", "pg_ro_host", "pg_host", "pghost", "host",
    ],
    "port": [
        "spring.datasource.port", "datasource.port",
        "mysql.port", "mysql_ro_port", "mysql_port", "db_port", "database.port", "db.port",
        "postgres.port", "postgresql.port", "pg.port",
        "postgres_port", "pg_ro_port", "pg_port", "pgport", "port",
    ],
    "user": [
        "spring.datasource.username", "spring.datasource.user", "spring_datasource_username",
        "datasource.username", "datasource.user",
        "mysql.username", "mysql.user", "mysql_ro_user", "mysql_user", "db_user",
        "postgres.username", "postgres.user", "postgresql.username", "postgresql.user",
        "postgres_user", "pg.username", "pg.user", "pg_ro_user", "pg_user", "pguser",
        "database.username", "database.user", "db.username", "db.user", "username", "user",
    ],
    "password": [
        "spring.datasource.password", "spring_datasource_password", "datasource.password",
        "mysql.password", "mysql_ro_pass", "mysql_password", "db_password",
        "postgres.password", "postgresql.password", "postgres_password",
        "pg.password", "pg_ro_pass", "pg_password", "pgpassword",
        "database.password", "db.password", "password", "pass",
    ],
    "database": [
        "spring.datasource.database", "datasource.database",
        "mysql.database", "mysql_ro_db", "mysql_database", "db_name",
        "postgres.database", "postgresql.database", "postgres_database",
        "pg.database", "pg_ro_db", "pg_database", "pgdatabase",
        "database.name", "database.database", "db.database", "database", "dbname",
    ],
}


def _lookup(norm, keys):
    for key in keys:
        for lk, (_, val) in norm.items():
            if lk == key or lk.endswith("." + key):
                if val not in (None, ""):
                    return resolve_placeholders(val)
    return None


def extract_db_config(mapping):
    norm = {k.lower(): (k, v) for k, v in mapping.items()}
    cfg = {}

    url = _lookup(norm, URL_KEYS)
    if url:
        parsed = parse_db_url(url)
        if parsed.get("dialect"):
            cfg["dialect"] = parsed["dialect"]
        cfg.update({k: v for k, v in parsed.items() if k != "dialect" and v not in (None, "")})

    for field, keys in FIELD_KEYS.items():
        if not cfg.get(field):
            value = _lookup(norm, keys)
            if value not in (None, ""):
                cfg[field] = value

    cfg.setdefault("port", "5432" if cfg.get("dialect") == "postgres" else "3306")
    return cfg


def detect_dialect(mapping):
    for key in mapping:
        lk = key.lower()
        if any(marker in lk for marker in PG_MARKERS):
            return "postgres"
    return "mysql"


def discover_config_files(project_dir, profile=None):
    dirs = [
        project_dir,
        os.path.join(project_dir, "config"),
        os.path.join(project_dir, "resources"),
        os.path.join(project_dir, "src", "main", "resources"),
    ]
    files = []
    if profile:
        for directory in dirs:
            for ext in (".yml", ".yaml", ".properties"):
                path = os.path.join(directory, f"application-{profile}{ext}")
                if os.path.isfile(path):
                    files.append(path)
    for directory in dirs:
        for name in CONFIG_FILE_NAMES:
            path = os.path.join(directory, name)
            if os.path.isfile(path):
                files.append(path)
    return list(dict.fromkeys(files))


def resolve_connection(args):
    for dialect, names in RO_ENV.items():
        host, port, user, password, database, default_port = names
        if os.environ.get(host):
            return {
                "dialect": dialect,
                "host": os.environ[host],
                "port": os.environ.get(port, default_port),
                "user": os.environ.get(user, ""),
                "password": os.environ.get(password, ""),
                "database": os.environ.get(database, ""),
                "source": f"env:{host}",
            }

    active = os.environ.get("SPRING_PROFILES_ACTIVE", "").split(",")[0].strip()
    profile = args.profile or active or None

    if args.config:
        candidates = [args.config]
    else:
        if profile and profile.lower() in PROD_PROFILES:
            raise ValueError(
                f"当前 profile 为 {profile}，拒绝自动连接生产数据源；请改用 dev/test 只读配置，"
                "或通过 --profile / --config / MYSQL_RO_* / PG_RO_* 显式指定"
            )
        candidates = discover_config_files(args.project, profile)

    searched = []
    for path in candidates:
        if not os.path.isfile(path):
            continue
        searched.append(path)
        mapping = load_mapping(path)
        cfg = extract_db_config(mapping)
        if cfg.get("host"):
            dialect = args.dialect if args.dialect != "auto" else (
                cfg.get("dialect") or detect_dialect(mapping)
            )
            default_port = RO_ENV[dialect][5]
            return {
                "dialect": dialect,
                "host": cfg["host"],
                "port": str(cfg.get("port") or default_port),
                "user": cfg.get("user", ""),
                "password": cfg.get("password", ""),
                "database": cfg.get("database", ""),
                "source": path,
            }

    raise ValueError(
        "未找到可用的数据库配置；请设置 MYSQL_RO_* / PG_RO_* 环境变量、传入 --config，"
        "或在项目内提供 .env / application.yml / application.properties / config.json。"
        f" 已搜索: {searched or args.project}"
    )


def validate_sql(sql):
    if not re.match(r"^(WITH\s+|SELECT\s+)", sql, re.IGNORECASE) or ";" in sql:
        return "Only a single SELECT/WITH query is allowed."
    lowered = re.sub(r"\s+", " ", sql.lower())
    if re.search(r"\binto\s+(out|dump)file\b|\bfor\s+(update|share)\b", lowered):
        return "Locking or file-writing SELECT statements are not allowed."
    return None


def collect_mysql(conn, sql, tables):
    result = {"tables": {}, "explain": None}
    with conn.cursor() as cur:
        for raw_table in tables:
            t = raw_table.strip()
            if not re.match(r"^[a-zA-Z0-9_]+$", t):
                continue
            cur.execute(f"SHOW CREATE TABLE `{t}`")
            ddl = cur.fetchone()
            cur.execute("SHOW TABLE STATUS LIKE %s", (t,))
            status = cur.fetchone()
            result["tables"][t] = {
                "ddl": (ddl.get("Create Table") or ddl.get("Create View")) if ddl else None,
                "est_rows": status.get("Rows") if status else None,
                "data_length_mb": round((status.get("Data_length") or 0) / 1024 / 1024, 2)
                if status else None,
            }
        cur.execute(f"EXPLAIN FORMAT=JSON {sql}")
        result["explain"] = cur.fetchone()
    return result


def collect_postgres(conn, sql, tables):
    result = {"tables": {}, "explain": None}
    with conn.cursor() as cur:
        try:
            cur.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
            conn.commit()
        except Exception:
            conn.rollback()
        for raw_table in tables:
            raw = raw_table.strip()
            if "." in raw:
                schema, name = raw.split(".", 1)
            else:
                schema, name = "public", raw
            if not re.match(r"^\w+$", schema) or not re.match(r"^\w+$", name):
                continue
            cur.execute(
                "SELECT column_name, data_type, is_nullable, column_default "
                "FROM information_schema.columns "
                "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
                (schema, name),
            )
            cols = cur.fetchall()
            cur.execute(
                "SELECT indexname, indexdef FROM pg_indexes "
                "WHERE schemaname = %s AND tablename = %s ORDER BY indexname",
                (schema, name),
            )
            indexes = cur.fetchall()
            cur.execute(
                "SELECT c.reltuples::bigint, pg_total_relation_size(c.oid) "
                "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = %s AND c.relname = %s",
                (schema, name),
            )
            stat = cur.fetchone() or (None, None)
            ddl_lines = [f"CREATE TABLE {schema}.{name} ("]
            for col in cols:
                line = f"  {col[0]} {col[1]}"
                if col[3] is not None:
                    line += f" DEFAULT {col[3]}"
                if col[2] == "NO":
                    line += " NOT NULL"
                ddl_lines.append(line + ",")
            ddl_lines.append(");")
            if indexes:
                ddl_lines.append("-- indexes:")
                ddl_lines.extend(f"-- {idx[1]}" for idx in indexes)
            result["tables"][name] = {
                "ddl": "\n".join(ddl_lines) if cols else None,
                "est_rows": max(int(stat[0]), 0) if stat[0] is not None else None,
                "data_length_mb": round((stat[1] or 0) / 1024 / 1024, 2),
                "indexes": [idx[1] for idx in indexes],
            }
        cur.execute(f"EXPLAIN (FORMAT JSON) {sql}")
        row = cur.fetchone()
        result["explain"] = row[0] if row else None
    return result


def connect_and_collect(cfg, sql, tables):
    dialect = cfg["dialect"]
    if dialect == "postgres":
        try:
            import psycopg2
        except ImportError as exc:
            raise RuntimeError("PostgreSQL 需要 psycopg2，请先执行 pip install psycopg2-binary") from exc
        conn = psycopg2.connect(
            host=cfg["host"], port=int(cfg["port"]), user=cfg["user"],
            password=cfg["password"], dbname=cfg["database"], connect_timeout=5,
        )
        try:
            return collect_postgres(conn, sql, tables)
        finally:
            conn.close()

    try:
        import pymysql
    except ImportError as exc:
        raise RuntimeError("MySQL 需要 pymysql，请先执行 pip install pymysql") from exc
    conn = pymysql.connect(
        host=cfg["host"], port=int(cfg["port"]), user=cfg["user"],
        password=cfg["password"], database=cfg["database"],
        connect_timeout=5, read_timeout=10, cursorclass=pymysql.cursors.DictCursor,
    )
    try:
        return collect_mysql(conn, sql, tables)
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description="只读采集 MySQL / PostgreSQL 慢 SQL 诊断上下文")
    parser.add_argument("sql", nargs="?", help="单条 SELECT / WITH 查询")
    parser.add_argument("tables", nargs="?", default="", help="涉及的表名，逗号分隔")
    parser.add_argument("--config", help="显式指定数据库配置文件")
    parser.add_argument("--profile", help="Spring profile，如 dev / test")
    parser.add_argument("--project", default=".", help="项目根目录，默认当前目录")
    parser.add_argument("--dialect", choices=("auto", "mysql", "postgres"), default="auto",
                        help="数据库类型，默认按配置自动识别")
    args = parser.parse_args()

    if not args.sql:
        print(json.dumps({
            "error": "Usage: inspect_sql.py <sql> [table1,table2] "
                     "[--config PATH] [--profile dev] [--project PATH] [--dialect auto|mysql|postgres]"
        }, ensure_ascii=False))
        sys.exit(1)

    sql = args.sql.strip().rstrip(";").strip()
    tables = args.tables.split(",") if args.tables else []

    err = validate_sql(sql)
    if err:
        print(json.dumps({"error": err}))
        sys.exit(1)

    try:
        cfg = resolve_connection(args)
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        sys.exit(1)

    try:
        collected = connect_and_collect(cfg, sql, tables)
    except Exception as exc:
        print(json.dumps({"error": f"执行失败: {exc}"}, ensure_ascii=False))
        sys.exit(1)

    result = {"config_source": cfg["source"], "dialect": cfg["dialect"]}
    result.update(collected)
    print(json.dumps(result, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
