from __future__ import annotations

import ast
import multiprocessing
import os
import sys
import threading
from typing import Any
import numpy as np
import pandas as pd

# Hard limits for a single query. Each query runs in its own short-lived
# child process, so when a limit is hit the process is killed outright -
# unlike a thread, which Python cannot stop and which keeps holding the GIL.
QUERY_TIMEOUT_SECONDS = 8
QUERY_MEMORY_LIMIT_MB = 512
MAX_CONCURRENT_QUERIES = 2

# Caps how many sandbox processes exist at once, so a burst of heavy
# queries can't exhaust a small server's RAM.
_query_slots = threading.BoundedSemaphore(MAX_CONCURRENT_QUERIES)


def _make_mp_context():
    """Linux (Render): 'forkserver' starts clean children that don't inherit
    the web server's threads or locks. Windows/macOS dev: 'spawn'."""
    if sys.platform.startswith("linux"):
        return multiprocessing.get_context("forkserver")
    return multiprocessing.get_context("spawn")


_mp_ctx = _make_mp_context()

# ALLOWLIST, not a blocklist: only attribute/method names listed here may be
# accessed on ANY object in the sandbox (df, pd, np, or anything derived
# from them). Anything not explicitly named — including every pandas/numpy
# I/O method (to_csv, to_pickle, to_sql, read_csv, read_pickle, eval,
# query...) and everything on Python's own object model (__class__,
# __globals__, __subclasses__...) — is refused by default.
ALLOWED_ATTRS = {
    # Selection & shape
    "loc", "iloc", "at", "iat", "columns", "index", "values", "shape",
    "dtypes", "dtype", "T", "empty", "size", "ndim",
    # Filtering / cleaning
    "head", "tail", "sample", "drop", "drop_duplicates", "duplicated",
    "isna", "isnull", "notna", "notnull", "dropna", "fillna", "between",
    "isin", "where", "mask", "clip",
    # Aggregation & stats
    "mean", "sum", "median", "min", "max", "std", "var", "count", "nunique",
    "unique", "value_counts", "describe", "corr", "cov", "mode", "quantile",
    "skew", "kurt", "cumsum", "cumprod", "cummax", "cummin", "rank", "diff",
    "pct_change", "div", "mul", "add", "sub", "rdiv", "rmul", "radd", "rsub",
    # Grouping / reshaping (no merge/join/concat — there's only ever one
    # dataframe in scope here, so those only enable expensive self-joins
    # with no real upside)
    "groupby", "agg", "aggregate", "sort_values", "sort_index",
    "reset_index", "set_index", "rename", "rename_axis", "nlargest",
    "nsmallest", "pivot_table", "pivot", "melt",
    # Type conversion & rounding — no file/network I/O in this list
    "astype", "round", "abs", "to_numeric", "to_datetime", "to_dict",
    "to_list", "tolist", "to_frame", "to_numpy", "map",
    # String accessor
    "str", "contains", "lower", "upper", "strip", "split", "replace",
    "startswith", "endswith", "len",
    # Datetime accessor
    "dt", "year", "month", "day", "hour", "weekday", "dayofweek",
    # Iteration helpers
    "items", "iterrows", "keys",
}


def _check_attr(name: str) -> None:
    if name.startswith("_"):
        raise ValueError(f"Access to '{name}' is not permitted.")
    if name not in ALLOWED_ATTRS:
        raise ValueError(f"'{name}' is not on the approved method list.")


class _SafetyVisitor(ast.NodeVisitor):
    """Walks the parsed code and only allows a narrow, known-safe subset of
    Python syntax: no imports, no function/class/lambda definitions, no
    dunder or private-name access, and only attribute names on the
    approved allowlist above. Anything else is refused before it can run."""

    ALLOWED_NODE_TYPES = (
        ast.Module, ast.Expr, ast.Assign, ast.AugAssign,
        ast.Load, ast.Store,
        ast.Name, ast.Attribute, ast.Call, ast.keyword,
        ast.Constant, ast.List, ast.Tuple, ast.Dict, ast.Set,
        ast.Subscript, ast.Slice,
        ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare,
        ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow,
        ast.USub, ast.UAdd, ast.Not, ast.Invert, ast.And, ast.Or,
        ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn,
        ast.ListComp, ast.comprehension,
        ast.IfExp, ast.FormattedValue, ast.JoinedStr,
    )

    def generic_visit(self, node):
        if not isinstance(node, self.ALLOWED_NODE_TYPES):
            raise ValueError(f"'{type(node).__name__}' is not permitted in a query.")
        super().generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute):
        _check_attr(node.attr)
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name):
        if node.id.startswith("_"):
            raise ValueError(f"Access to '{node.id}' is not permitted.")
        self.generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp):
        # 10**10**10 would take forever to compute, so exponents must be a
        # plain number like 2, 0.5 or -1 - never another expression.
        if isinstance(node.op, ast.Pow):
            exp = node.right
            if isinstance(exp, ast.UnaryOp) and isinstance(exp.op, (ast.USub, ast.UAdd)):
                exp = exp.operand
            if not (isinstance(exp, ast.Constant)
                    and isinstance(exp.value, (int, float))
                    and abs(exp.value) <= 100):
                raise ValueError("Exponents must be a plain number no larger than 100.")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call):
        # Only two shapes of call are allowed: calling a method on something
        # (df.mean(), validated separately by visit_Attribute), or calling
        # one of a small set of harmless bare functions.
        if isinstance(node.func, ast.Attribute):
            pass
        elif isinstance(node.func, ast.Name):
            if node.func.id not in {"round", "len", "abs", "str", "int", "float", "bool", "min", "max", "sum", "sorted", "list", "dict"}:
                raise ValueError(f"Calling '{node.func.id}' is not permitted.")
        else:
            raise ValueError("This kind of function call is not permitted.")
        self.generic_visit(node)


def is_safe_code(code_str: str) -> tuple[bool, str]:
    """Parses the code into its real syntax tree and checks every node
    against the allowlist. Returns (True, "") if safe, or (False, reason)."""
    try:
        tree = ast.parse(code_str.strip())
    except SyntaxError as e:
        return False, f"Syntax error: {e}"

    try:
        _SafetyVisitor().visit(tree)
    except ValueError as e:
        return False, str(e)

    return True, ""


SAFE_BUILTINS = {
    "len": len, "round": round, "abs": abs, "min": min, "max": max,
    "sum": sum, "sorted": sorted, "list": list, "dict": dict,
    "str": str, "int": int, "float": float, "bool": bool,
}


def _apply_memory_limit() -> None:
    """Linux only: lets the child grow by at most QUERY_MEMORY_LIMIT_MB beyond
    what it already uses. Past that, Python raises MemoryError instead of the
    whole server being OOM-killed. No-op on Windows/macOS."""
    try:
        import resource
        with open("/proc/self/statm") as f:
            current = int(f.read().split()[0]) * os.sysconf("SC_PAGE_SIZE")
        limit = current + QUERY_MEMORY_LIMIT_MB * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    except (ImportError, OSError, ValueError):
        pass


def _sandbox_child(conn, cleaned_code: str, df: pd.DataFrame) -> None:
    """Runs inside the child process. Always reports back through the pipe."""
    _apply_memory_limit()
    safe_globals = {"__builtins__": SAFE_BUILTINS, "pd": pd, "np": np, "df": df}
    local_vars: dict[str, Any] = {}
    try:
        exec(cleaned_code, safe_globals, local_vars)
        if "result" not in local_vars:
            conn.send(("error", "Pandas query must assign output to `result`."))
        else:
            conn.send(("ok", local_vars["result"]))
    except MemoryError:
        conn.send(("error", "This query needed too much memory and was stopped - try a narrower question."))
    except Exception as exc:
        try:
            conn.send(("error", f"{type(exc).__name__}: {exc}"))
        except Exception:
            pass
    finally:
        conn.close()


def _run_in_child(cleaned_code: str, df: pd.DataFrame) -> Any:
    receiver, sender = _mp_ctx.Pipe(duplex=False)
    proc = _mp_ctx.Process(target=_sandbox_child, args=(sender, cleaned_code, df), daemon=True)
    proc.start()
    sender.close()
    try:
        if not receiver.poll(QUERY_TIMEOUT_SECONDS):
            raise ValueError("This query took too long to run and was stopped - try a simpler question.")
        try:
            status, payload = receiver.recv()
        except EOFError:
            # Child died without answering (e.g. killed by the OS for memory).
            raise ValueError("This query used too many resources and was stopped - try a narrower question.")
    finally:
        receiver.close()
        if proc.is_alive():
            proc.kill()
        proc.join(timeout=2)

    if status == "error":
        raise ValueError(payload)
    return payload


def execute_pandas_query(code_str: str, df: pd.DataFrame) -> Any:
    """Validates the code against the AST allowlist, then runs it in a
    separate, killable process with time and memory limits."""
    safe, reason = is_safe_code(code_str)
    if not safe:
        raise ValueError(f"Security validation error: {reason}")

    cleaned_code = code_str.strip()
    if "\n" not in cleaned_code and not cleaned_code.startswith("result"):
        cleaned_code = f"result = {cleaned_code}"

    if not _query_slots.acquire(timeout=QUERY_TIMEOUT_SECONDS):
        raise ValueError("The analysis engine is busy right now - please try again in a few seconds.")
    try:
        return _run_in_child(cleaned_code, df)
    finally:
        _query_slots.release()