"""Read-only device and catalog inspection for the observed Sybase 4.2 layout."""

import csv
import struct
from itertools import islice
from pathlib import Path

PAGE_SIZE = 2048
_MAX_CATALOG_PAGES = 512
_MAX_EXPORT_COLUMNS = 20000
_HEADER = struct.Struct('<4I')
_MASTER_BOOT = struct.pack('<7I', PAGE_SIZE, 1, 0, 34, 2, 0, 5)
_ALLOCATION_OBJECT = 99
_LOG_OBJECT = 8
_CATALOG_OBJECTS = {
    1: 'sysobjects', 2: 'sysindexes', 3: 'syscolumns', 4: 'systypes',
    30: 'sysdatabases', 31: 'sysusages', 35: 'sysdevices',
}


def _variable_fields(row: bytes, count: int) -> list[str]:
    """Decode short variable fields in the fixed catalog row profiles."""
    trailer = len(row) - count - 2
    if trailer < 4 or row[0] != count or row[trailer] != count + 1:
        raise ValueError('Unexpected catalog row trailer')
    offsets = list(row[trailer + 1:][::-1])
    if offsets[-1] != trailer or offsets[0] < 4 or offsets != sorted(offsets):
        raise ValueError('Invalid catalog field offsets')
    return [row[start:end].decode('latin-1')
            for start, end in zip(offsets, offsets[1:], strict=False)]


class _Device:
    def __init__(self, stream, pages: int, bias: int):
        self.stream = stream
        self.pages = pages
        self.bias = bias

    def page(self, number: int) -> bytes:
        physical = number + self.bias
        if not 0 <= physical < self.pages:
            raise ValueError('Catalog page falls outside the device')
        self.stream.seek(physical * PAGE_SIZE)
        data = self.stream.read(PAGE_SIZE)
        if len(data) != PAGE_SIZE:
            raise ValueError('Truncated catalog page')
        return data

    def rows(self, first: int, object_id: int):
        previous, page = 0, first
        seen = set()
        while page:
            if page in seen or len(seen) >= _MAX_CATALOG_PAGES:
                raise ValueError('Catalog page chain loops or exceeds the page limit')
            seen.add(page)
            data = self.page(page)
            number, following, prior, obj = _HEADER.unpack_from(data)
            slots, free = struct.unpack_from('<H4xH', data, 20)
            if ((number, prior, obj) != (page, previous, object_id)
                    or data[22:24] != b'\0\0'
                    or not 32 <= free <= PAGE_SIZE - 2 * slots):
                raise ValueError('Unexpected catalog data page')
            offsets = sorted(offset for slot in range(slots)
                             if (offset := struct.unpack_from('<H', data, PAGE_SIZE - 2 * (slot + 1))[0]))
            if (len(offsets) != len(set(offsets))
                    or any(not 32 <= offset < free for offset in offsets)):
                raise ValueError('Invalid catalog row directory')
            bounds = [*offsets, free]
            for start, end in zip(bounds, bounds[1:], strict=False):
                yield data[start:end]
            previous, page = page, following


def _catalog_locations(device: _Device, master: bool) -> dict[int, int]:
    names = {struct.unpack_from('<I', row, 4)[0]: _variable_fields(row, 1)[0]
             for row in device.rows(1, 1)}
    required = _CATALOG_OBJECTS if master else {oid: _CATALOG_OBJECTS[oid] for oid in (1, 2, 3, 4)}
    if any(names.get(oid) != name for oid, name in required.items()):
        raise ValueError('Expected Sybase system objects are missing')
    # Page 24 is the sysindexes bootstrap page in the captured 4.2 profile.
    locations = {}
    for row in device.rows(24, 2):
        index, oid = struct.unpack_from('<HI', row, 2)
        if index in (0, 1) and oid in required:
            first = struct.unpack_from('<I', row, 28)[0]
            if not first or oid in locations:
                raise ValueError('Invalid catalog index entry')
            locations[oid] = first
    if locations.keys() != required.keys() or locations[1] != 1 or locations[2] != 24:
        raise ValueError('Expected catalog chains are missing')
    return locations


def _master_catalog(device: _Device, locations: dict[int, int]) -> dict:
    databases = {}
    for row in device.rows(locations[30], 30):
        dbid = struct.unpack_from('<H', row, 2)[0]
        databases[dbid] = _variable_fields(row, 1)[0]

    # The high byte of a virtual page address is the device number.
    devices = {}
    for row in device.rows(locations[35], 35):
        status, low, high, controller = struct.unpack_from('<HIIH', row, 2)
        if not status & 2 or controller:
            continue
        number = low >> 24
        if high >> 24 != number or high < low or number in devices:
            raise ValueError('Invalid physical device address range')
        name, path = _variable_fields(row, 2)
        devices[number] = {'number': number, 'name': name, 'path': path, 'low': low,
                           'pages': high - low + 1, 'allocations': []}

    for row in device.rows(locations[31], 31):
        dbid, segments, start, size, virtual = struct.unpack_from('<HIIII', row, 2)
        entry = devices.get(virtual >> 24)
        if (entry is None or dbid not in databases or not size or virtual < entry['low']
                or virtual + size > entry['low'] + entry['pages']):
            raise ValueError('Database allocation falls outside its device')
        entry['allocations'].append({
            'database_id': dbid, 'database': databases[dbid], 'start_page': start,
            'pages': size, 'device_page': virtual - entry['low'],
            'role': 'log' if segments == 4 else 'data',
        })
    for entry in devices.values():
        ordered = sorted(entry['allocations'], key=lambda allocation: allocation['device_page'])
        if any(a['device_page'] + a['pages'] > b['device_page']
               for a, b in zip(ordered, ordered[1:], strict=False)):
            raise ValueError('Database allocations overlap on a physical device')
    return {'devices': list(devices.values())}


def _schema_rows(device: _Device, locations: dict[int, int]) -> list[tuple]:
    tables = {}
    for row in device.rows(locations[1], 1):
        if row[60:62] == b'U ':
            owner, oid = struct.unpack_from('<HI', row, 2)
            if oid in tables:
                raise ValueError('Duplicate table object ID')
            tables[oid] = (owner, _variable_fields(row, 1)[0])

    types = {struct.unpack_from('<H', row, 4)[0]: _variable_fields(row, 1)[0]
             for row in device.rows(locations[4], 4)}
    columns = {}
    for row in device.rows(locations[3], 3):
        oid, ordinal, status, storage_type, width, offset, user_type = struct.unpack_from(
            '<IBBBBhH', row, 4)
        if oid not in tables:
            continue
        key = oid, ordinal
        if not ordinal or key in columns or user_type not in types or len(columns) >= _MAX_EXPORT_COLUMNS:
            raise ValueError('Invalid, duplicate or excessive catalog columns')
        column = _variable_fields(row, 1)[0]
        owner, table = tables[oid]
        columns[key] = (owner, table, oid, ordinal, column, types[user_type], width,
                        bool(status & 8), storage_type, offset)
    if {oid for oid, _ in columns} != tables.keys():
        raise ValueError('Missing column metadata for a user table')
    return sorted(columns.values(), key=lambda row: (row[1].casefold(), row[0], row[2], row[3]))


def inspect_sybase_device(path: Path) -> tuple[dict, list[tuple]] | None:
    """Identify a complete page-aligned candidate and read only its catalog."""
    size = path.stat().st_size
    if size < 5 * PAGE_SIZE or size % PAGE_SIZE:
        return None
    pages = size // PAGE_SIZE
    with path.open('rb') as stream:
        master = stream.read(len(_MASTER_BOOT)) == _MASTER_BOOT
        device = _Device(stream, pages, 4 if master else 0)
        head = device.page(0)
        logical, following, prior, obj, flag, dbid = struct.unpack_from('<6I', head)
        if obj != _ALLOCATION_OBJECT or prior or not 0 < dbid < 32768:
            return None
        result = {'role': 'master' if master else 'data', 'pages': pages,
                  'database_id': dbid, 'start_page': logical}
        if logical:
            if master or flag or logical % 256:
                return None
            for i in range(1, 4):
                page, _, _, oid = _HEADER.unpack_from(device.page(i))
                if (page, oid) != (logical + i, _LOG_OBJECT):
                    return None
            result['role'] = 'log'
            return result, []

        if flag != 1 or not following or (master and dbid != 1):
            return None
        # Bootstrap names on the first catalog leaf distinguish the format
        # before recording a device with partially unreadable later pages.
        expected = {oid: _CATALOG_OBJECTS[oid] for oid in (1, 2, 3)}
        known = {}
        try:
            for row in islice(device.rows(1, 1), 32):
                oid = struct.unpack_from('<I', row, 4)[0]
                if oid in expected:
                    known[oid] = _variable_fields(row, 1)[0]
                if known == expected:
                    break
        except (ValueError, struct.error):
            return None
        if known != expected:
            return None

        try:
            locations = _catalog_locations(device, master)
        except (ValueError, struct.error) as exc:
            result['catalog_error'] = str(exc)
            return result, []

        errors = []
        if master:
            try:
                result.update(_master_catalog(device, locations))
            except (ValueError, struct.error) as exc:
                errors.append(str(exc))
        try:
            columns = _schema_rows(device, locations)
        except (ValueError, struct.error) as exc:
            errors.append(str(exc))
            columns = []
        if errors:
            result['catalog_error'] = '; '.join(errors)
        if columns:
            result['tables'] = len({row[2] for row in columns})
            result['columns'] = len(columns)
        return result, columns


def write_sybase_schema(path: Path, database_id: int, columns: list[tuple]) -> None:
    def csv_cell(value):
        # Identifiers are untrusted disk bytes and CSV is opened in spreadsheets.
        if isinstance(value, str) and (value[:1] in ('\t', '\r', '\n')
                                       or value.lstrip()[:1] in ('=', '+', '-', '@')):
            return "'" + value
        return value

    with path.open('w', encoding='utf-8', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(('database_id', 'owner_id', 'table', 'object_id', 'column_id',
                         'column', 'declared_type', 'length_bytes', 'allows_null',
                         'storage_type_code', 'storage_offset'))
        writer.writerows((database_id, *(csv_cell(value) for value in row)) for row in columns)


# vim: ts=4 sw=4 et
