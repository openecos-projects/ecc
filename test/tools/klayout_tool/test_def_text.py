import gzip

from chipcompiler.tools.klayout_tool.def_text import read_def_text, strip_def_comments


def test_comments_go_but_an_escaped_hash_stays():
    assert strip_def_comments("PINS 1 ; # a ; b\n- a\\#1 ;\n") == "PINS 1 ; \n- a\\#1 ;\n"


def test_reads_gzipped_def_without_the_suffix(tmp_path):
    path = tmp_path / "top.def"
    with gzip.open(path, "wt", encoding="utf-8") as file:
        file.write("DIEAREA ( 0 0 ) ( 10 10 ) ; # die\n")

    assert read_def_text(path) == "DIEAREA ( 0 0 ) ( 10 10 ) ; \n"
