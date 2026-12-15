# ERB1 version 1

A frame is one little-endian stream. Fields are contiguous without alignment
padding. Gzip wraps the whole stream when the manifest declares `gzip+bin`.
The `+base` suffix identifies a checkpoint relative to the indexed anchor.

| Section, in order | Layout |
| --- | --- |
| Header | ASCII ERB1, u16 version 1, u16 flags, u32 sequence, i64 base revision, u32 base checkpoint, u32 logical upsert count |
| String table | u32 count, then repeated u32 byte length and UTF-8 bytes |
| Regular grids | u32 count, then descriptors described below |
| Upserts | u32 chunk count, then column groups described below |
| Removals | Compact key list |
| Translations | u32 count, then repeated compact key and two i64 offsets |
| Full state | When checkpoint or nonincremental, touched list, restored list, deleted map |
| Incremental state | When incremental, touched_add, deleted_remove, restored_add, restored_remove lists, then deleted_add map |

Flag bits 0, 1, and 2 mean checkpoint, base present, and incremental state.
All other bits are zero. A missing base has a zero value. Both state sections
are present when both conditions hold. Maps use u64 byte lengths and JSON object
bytes. An empty deleted map can also use zero length. EOF follows state.

String indices are u32. Entry zero is empty. For optional geometry strings the
writer uses zero for missing fields and interns an explicitly present empty
string separately. This preserves field presence when hashing grid JSON.

## Grids

Each descriptor contains three indices (kind, layer, name), u8 axis, u8 segment
flag, six i64 values (span low, span high, width, bbox pad, origin, pitch), and
u32 count. Coordinates advance from origin by positive pitch. In horizontal
orientation a point is (along, varying). Vertical orientation swaps its axes.
Segment endpoints are (low, coord) and (high, coord) and the bounding box pads
both axes at both ends. A plain box goes from (low, coord) to (high, coord +
width). The object key hashes the reconstructed compact, sorted UTF-8 JSON with
64-bit FNV-1a and ordinal zero. Additional properties and distinct identities
require ordinary upserts.

## Chunk columns

Each chunk starts with u32 kind index, u32 row count and u16 flags. Only bit
zero is defined. It selects i64 bbox columns in place of i32. Every column
mode or tag is one byte. Arrays have one entry per row unless otherwise noted.

1. Keys. Mode 0 is an index array. Mode 1 is a u64 hash array, then ordinal
   mode 0 (all zero) or 1 (u32 array). Modes 2, 3 and 4 derive the key from
   `inst:` + name, `halo:` + name, or kind. Mode 5 interleaves a tag with each
   row's payload, using the same modes 0–4. Tag 1 carries u64 hash and u32
   ordinal. Canonical keys use 16 lowercase hex digits and decimal ordinal.
2. Name, layer, master. Each has mode 0 for absent, 1 for a single index, or
   2 for an index array.
3. Orient. Mode 0 is absent. Mode 1 gives a tag array, followed by all i64
   codes for tag 1, then all string indices for tag 2. Tag 0 has no payload.
4. Bounds. Two i64 origins, then four arrays of the selected width. X and Y
   deltas apply to the preceding low coordinate, starting at the origin.
   Widths and heights add to the reconstructed lows with checked arithmetic.
5. Net kind. Modes 0–3 select absent, power, signal or pin. Mode 4 has a tag
   array (same meanings plus 4 for custom), then indices for all custom tags.
6. Placed. Modes 0–2 select absent, true or false. Mode 3 has a tag array.
7. Segments. Mode 0 is absent. Mode 1 carries a u32 count, u32 local indices
   and five i64 arrays for begin X/Y, end X/Y and width.
8. Pins, then extra attributes. Each block has a u64 byte length. A nonempty
   block starts with a u32 entry count, then repeated u32 local index, u32 JSON
   length and JSON bytes. Pins hold the pins value. Extras hold object fields.

A compact key list is a u32 count and interleaved tagged keys. Tag 0 carries
one explicit string index. Tag 1 carries a kind index, u64 hash and u32 ordinal.
State lists preserve their encoded order.

The producer splits chunks at 16,384 rows or before an unrepresentable
coordinate jump. The reader accepts 1–65,536 rows. A box spanning more than
i64::MAX in either dimension requires the JSON frame encoding. Format readers
bound string and collection sizes before expansion and validate the logical
upsert count, including skipped grids.
