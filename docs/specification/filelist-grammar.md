# Filelist Grammar Specification

This document defines the formal grammar for the filelist parser used in ChipCompiler.

## Scope

Filelist files are used by EDA tools to specify RTL source files and compiler
options. The ChipCompiler parser supports a subset of common filelist syntax.

## Supported Syntax

- File paths (relative and absolute)
- Comments (`#`, `//`, `` ` ``)
- Empty lines
- Quoted paths (single and double quotes)
- Include directory directives (`+incdir+`)
- Inline comments

## Unsupported or Ignored

- `-f`, `-v`, `-y` are rejected with `ValueError`
- Other `+` or `-` options are ignored

## EBNF Grammar

```ebnf
(* Top-level structure *)
filelist = { line } ;

(* Line types *)
line = empty_line
     | comment_line
     | incdir_directive
     | file_path
     | unsupported_option
     | unknown_option ;

(* Empty line *)
empty_line = [ whitespace ] ;

(* Comment line *)
comment_line = [ whitespace ] line_comment_marker { any_char } ;
line_comment_marker = "#" | "//" | "`" ;

(* +incdir directive *)
incdir_directive = [ whitespace ] "+incdir+" incdir_path { "+" incdir_path } [ "+" ] [ inline_comment ] ;
incdir_path = [ whitespace ] path_value [ whitespace ] ;

(* File path *)
file_path = [ whitespace ] path_value [ inline_comment ] ;

(* Unsupported options (raise ValueError) *)
unsupported_option = [ whitespace ] unsupported_flag [ whitespace { any_char } ] ;
unsupported_flag = "-f" | "-v" | "-y" ;

(* Other options (skipped silently) *)
unknown_option = [ whitespace ] ( "+" | "-" ) { any_char } ;

(* Path value (quoted or unquoted) *)
path_value = quoted_path | unquoted_path ;
quoted_path = ( '"' { any_char - '"' } '"' )
            | ( "'" { any_char - "'" } "'" ) ;
unquoted_path = ? nonempty path text up to the first inline comment, or
                  unquoted "+" separator within an include directive ? ;

(* Inline comment *)
inline_comment = [ whitespace ] inline_comment_marker { any_char } ;
inline_comment_marker = "#" | "//" ;

(* Whitespace *)
whitespace = space_char { space_char } ;
space_char = ? Unicode whitespace within a line ? ;

(* Any character *)
any_char = ? any Unicode character ? ;
```

A source line denotes one path. Leading and trailing whitespace is trimmed; internal spaces in an unquoted source path are retained. Use quotes for portability. Unsupported flags are matched as whole tokens (`-f list.f` raises an error; `-ffoo` is skipped).

Inline comment markers (`#`, `//`) outside quotes start inline comments;
inside a quoted path value (`"a#b.v"`, `'dir//1'`), `#`, `//`, whitespace, and
(within `+incdir+`) `+` are preserved literally. Quotes only open at the start
of a path value, so an apostrophe inside an unquoted filename (`o'hare.v # rtl`)
does not swallow a trailing inline comment; when targeting shell-style front-end
scanners such as `rtl_inputs.py`, quote paths that contain apostrophes. Only
`#` and `//` start inline comments; a backtick only starts a comment at the
beginning of a line.

## Testing

See `test/utility/filelist/` and `test/data/test_workspace_filelist.py` for test coverage:

- Basic filelist parsing
- `+incdir` directive parsing
- Comment handling (all types)
- Quote handling (single/double)
- Inline comment removal
- Whitespace handling (leading, trailing, tabs)
- Unsupported option detection
- Path resolution (relative/absolute)
- File validation
- Edge cases (empty files, missing files, mixed paths)

## References

- VCS User Guide - [User Guide](https://picture.iczhiku.com/resource/eetop/WhKDeOKWsJfQibVv.pdf)
