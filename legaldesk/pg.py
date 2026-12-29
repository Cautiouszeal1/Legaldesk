"""Small PostgreSQL driver over the system libpq, with the same surface the app uses from sqlite3."""
import ctypes as C
import ctypes.util

_lib = None


class Error(Exception):
    pass


class IntegrityError(Error):
    pass


def _libpq():
    global _lib
    if _lib is None:
        lib = C.CDLL(ctypes.util.find_library("pq") or "libpq.so.5")
        V, S, I = C.c_void_p, C.c_char_p, C.c_int
        for name, res, args in (
                ("PQconnectdb", V, [S]), ("PQstatus", I, [V]), ("PQerrorMessage", S, [V]), ("PQfinish", None, [V]),
                ("PQexec", V, [V, S]), ("PQexecParams", V, [V, S, I, V, C.POINTER(S), V, V, I]),
                ("PQresultStatus", I, [V]), ("PQresultErrorField", S, [V, I]), ("PQresultErrorMessage", S, [V]),
                ("PQntuples", I, [V]), ("PQnfields", I, [V]), ("PQfname", S, [V, I]), ("PQftype", C.c_uint, [V, I]),
                ("PQgetisnull", I, [V, I, I]), ("PQgetvalue", S, [V, I, I]), ("PQclear", None, [V])):
            fn = getattr(lib, name)
            fn.restype, fn.argtypes = res, args
        _lib = lib
    return _lib


class Row(dict):
    """Row addressable by column name or position, like sqlite3.Row."""

    def __getitem__(self, key):
        return list(self.values())[key] if isinstance(key, int) else super().__getitem__(key)


class Result:
    def __init__(self, rows):
        self.rows = rows
        self.lastrowid = rows[0].get("id") if rows else None

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


CASTS = {16: lambda s: s == "t", 17: lambda s: bytes.fromhex(s[2:]), 20: int, 21: int, 23: int,
         700: float, 701: float, 1700: float}


def _number(sql):
    parts = sql.split("?")
    return parts[0] + "".join(f"${i}{p}" for i, p in enumerate(parts[1:], 1))


def _encode(value):
    if value is None:
        return None
    if isinstance(value, bytes):
        return ("\\x" + value.hex()).encode()
    if isinstance(value, bool):
        value = int(value)
    return str(value).replace("\x00", "").encode()


class Connection:
    def __init__(self, url):
        self.lib = _libpq()
        self.con = self.lib.PQconnectdb(url.encode())
        if self.lib.PQstatus(self.con) != 0:
            message = self.lib.PQerrorMessage(self.con).decode(errors="replace")
            self.close()
            raise Error(f"Database connection failed: {message}")

    def _read(self, res):
        lib = self.lib
        if not res:
            raise Error(lib.PQerrorMessage(self.con).decode(errors="replace"))
        try:
            if lib.PQresultStatus(res) not in (1, 2):  # command ok, tuples ok
                state = (lib.PQresultErrorField(res, ord("C")) or b"").decode()
                kind = IntegrityError if state.startswith("23") else Error
                raise kind(lib.PQresultErrorMessage(res).decode(errors="replace"))
            cols = [(lib.PQfname(res, j).decode(), CASTS.get(lib.PQftype(res, j)))
                    for j in range(lib.PQnfields(res))]
            rows = []
            for i in range(lib.PQntuples(res)):
                row = Row()
                for j, (name, cast) in enumerate(cols):
                    if lib.PQgetisnull(res, i, j):
                        row[name] = None
                    else:
                        text = lib.PQgetvalue(res, i, j).decode()
                        row[name] = cast(text) if cast else text
                rows.append(row)
            return Result(rows)
        finally:
            lib.PQclear(res)

    def execute(self, sql, args=()):
        values = [_encode(a) for a in args]
        array = (C.c_char_p * len(values))(*values) if values else None
        return self._read(self.lib.PQexecParams(
            self.con, _number(sql).encode(), len(values), None, array, None, None, 0))

    def executescript(self, sql):
        self._read(self.lib.PQexec(self.con, sql.encode()))

    def close(self):
        if self.con:
            self.lib.PQfinish(self.con)
            self.con = None
