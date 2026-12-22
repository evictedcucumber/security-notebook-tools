import json

import pytest

from security_notebook_tools import _kql as kql
from security_notebook_tools._exceptions import ConfigurationError


def _texts(text):
    return [(t.kind, t.text) for t in kql.tokenize(text)]


def test_tokenize_basics():
    assert _texts("T | where a == 'x' // c\n| take 5") == [
        ("id", "T"),
        ("p", "|"),
        ("id", "where"),
        ("id", "a"),
        ("p", "="),
        ("p", "="),
        ("str", "x"),
        ("p", "|"),
        ("id", "take"),
        ("num", "5"),
    ]


def test_strings_hide_their_content():
    for text in [
        'print "a // b | union *"',
        "print 'it\\'s'",
        'print @"C:\\"',  # verbatim: a backslash is not an escape
        "print @'it''s'",
        "print ```multi\nline \" ' //```",
        "print ~~~x ``` y~~~",
        'print h"obfuscated"',
    ]:
        assert [t.text for t in kql.tokenize(text)][0] == "print", text
        assert all(t.kind != "id" or t.text == "print" for t in kql.tokenize(text)), text


def test_verbatim_backslash_does_not_swallow_following_code():
    tokens = kql.tokenize('print @"C:\\" ; Aux_CL ; print @"x"')
    assert "Aux_CL" in [t.text for t in tokens]


def test_escaped_identifiers():
    tokens = kql.tokenize('[\'My Table\'] | project ["A b"], x["key"]')
    quoted = [t.text for t in tokens if t.quoted]
    assert quoted == ["My Table", "A b"]
    assert ("str", "key") in _texts("x['key']")


@pytest.mark.parametrize(
    "text",
    [
        "['A'] | take 1",
        "T | project ['A']",
        "T | where ['A'] == 1",
        "union ['A']",
        "union T, ['A']",
        "T | join (['A'] | take 1) on x",
        "let x = ['A']; x",
        "T | extend ['A'] = 1",
        "T | extend b = dynamic(1) | union ['A']",
        "T | extend b = dynamic(1 | union ['A'])",
        "x.['A']",
        # a "(" ends the dynamic literal, so a name inside it is still a name
        "print dynamic([toscalar(['A'] | count)])",
        "print dynamic([(['A'] | count)])",
        "print dynamic([1, (['A'])])",
        "union withsource=dynamic ((['A']))",
        "union withsource=dynamic (['A'])",
        "T | join kind=inner hint.remote=dynamic (['A']) on x",
        "T | extend a = x.dynamic(['A'])",
    ],
)
def test_a_string_in_brackets_is_a_name_wherever_a_name_can_stand(text):
    tokens = kql.tokenize(text)
    assert [t.text for t in tokens if t.quoted] == ["A"]
    assert not [t for t in tokens if t.kind == "str"]


@pytest.mark.parametrize(
    "text",
    [
        "T | join kind=inner ['A'] on x",
        "T | join kind=inner hint.remote=left ['A'] on x",
        "T | join hint.num_partitions=5 hint.remote=left ['A'] on x",
        "T | lookup kind=leftouter ['A'] on x",
        "union kind=outer ['A']",
        "union withsource=S ['A']",
        "union isfuzzy=true withsource=S ['A'], ['B']",
        "T | union kind=outer ['A']",
    ],
)
def test_a_name_after_the_parameters_of_a_source_operator_is_a_name(text):
    assert "A" in [t.text for t in kql.tokenize(text) if t.quoted]


@pytest.mark.parametrize(
    "text", ["T | extend a = p['A']", "T | where a == p['A']", "T | extend kind = p['A']"]
)
def test_a_name_after_a_column_assignment_is_an_index(text):
    assert not [t for t in kql.tokenize(text) if t.quoted]


@pytest.mark.parametrize(
    "text",
    [
        "x['A']",
        "x ['A']",
        "x['b']['A']",
        "x.y['A']",
        "f(x)['A']",
        "dynamic(1)['A']",
        "datatable(a:string)['A']",
        "datatable(a:string)['']",
        "dynamic(['A'])",
        "dynamic([['A'], ['B']])",
        "dynamic({'k': ['A']})",
        "dynamic(['C:\\Windows'])",
        "dynamic([''])",
        "T | extend b = tostring(p['A'])",
    ],
)
def test_a_string_in_brackets_is_a_value_after_a_value_or_in_a_dynamic_literal(text):
    tokens = kql.tokenize(text)
    assert not [t for t in tokens if t.quoted]
    assert [t for t in tokens if t.kind == "str"]


@pytest.mark.parametrize(
    "text",
    [
        "['B' '']",
        "['B''']",
        "print toscalar(['B' ''] | count)",
        "T | where a in (['B' ''] | project a)",
        "['_Im_NetworkSession' '']()",
        'let x = toscalar(["U" @""] | count); print x',
    ],
)
def test_an_escaped_name_of_adjacent_strings_is_refused(text):
    with pytest.raises(ConfigurationError, match="adjacent strings"):
        kql.tokenize(text)


@pytest.mark.parametrize(
    "text", ["x['A' 'B']", "dynamic(['A' 'B'])", "T | extend a = Props['A' 'B']"]
)
def test_adjacent_strings_in_a_value_position_stay_values(text):
    assert not [t for t in kql.tokenize(text) if t.quoted]


def test_a_string_in_brackets_still_needs_a_safe_name():
    for text in ["T | where ['a\\b'] == 1", "T | where [''] == 1", "union T, ['']"]:
        with pytest.raises(ConfigurationError, match="escaped name"):
            kql.tokenize(text)


@pytest.mark.parametrize(
    ("text", "body"),
    [
        ('h"obfuscated"', "obfuscated"),
        ("H'obfuscated'", "obfuscated"),
        ('h@"C:\\"', "C:\\"),
        ("h@'it''s'", "it''s"),
        ('h"a\\"b"', 'a\\"b'),
    ],
)
def test_obfuscated_strings_are_one_string_token(text, body):
    (token,) = kql.tokenize(text)
    assert (token.kind, token.text, token.raw) == ("str", body, text)


def test_a_prefix_letter_is_only_a_prefix_when_glued_to_the_quote():
    assert _texts('h "x"') == [("id", "h"), ("str", "x")]
    assert _texts('hh"x"') == [("id", "hh"), ("str", "x")]
    assert _texts('xh"x"') == [("id", "xh"), ("str", "x")]
    assert _texts("5h 'x'") == [("num", "5h"), ("str", "x")]
    for text in ['@h"x"', 'h"open', "h@'open"]:
        with pytest.raises(ConfigurationError, match="unterminated"):
            kql.tokenize(text)


def test_an_obfuscated_string_does_not_swallow_the_code_after_it():
    for text in ['print h@"C:\\"; Aux_CL | take 1; print h@"x"', 'print h"a\\"b"; Aux_CL']:
        assert "Aux_CL" in [t.text for t in kql.tokenize(text)]


@pytest.mark.parametrize(
    "text",
    [
        "print 'open",
        'print "open',
        'print "line\nbreak"',
        "print @'open",
        "print ```open",
        'print @h"x"',
        "print \u00e9",
        "print \x00",
        "T // c\x85 U",
        "T | where ['a\\b'] == 1",
        "T | where [''] == 1",
    ],
)
def test_tokenize_rejects_what_it_cannot_read_with_certainty(text):
    with pytest.raises(ConfigurationError):
        kql.tokenize(text)


@pytest.mark.parametrize(
    "text",
    [
        "T | where Name == 'caf\u00e9'",
        'T | where Name == "caf\u00e9"',
        "T | where Name == @'caf\u00e9'",
        "T | where Name == h'caf\u00e9'",
        'T | where Name == """caf\u00e9"""',
        "T | where Name == ```caf\u00e9```",
        "T | where Name == '\u4e2d\u6587' // \u00e9",
    ],
)
def test_non_ascii_is_allowed_inside_strings(text):
    assert kql.tokenize(text)[0].text == "T"


@pytest.mark.parametrize(
    "text",
    [
        "T | where caf\u00e9 == 1",
        "T | take 1\u00e9",
        "T | where a \u2013 b",
        "\u00e9",
        "T | where a ==\u00a01",
    ],
)
def test_non_ascii_is_refused_outside_strings(text):
    with pytest.raises(ConfigurationError, match=r"unexpected character \(U\+[0-9A-F]{4}\)"):
        kql.tokenize(text)


def test_comment_may_contain_non_ascii():
    assert [t.text for t in kql.tokenize("T // caf\u00e9\n| take 1")][0] == "T"


def test_strip_noise_never_raises():
    assert kql.strip_noise("a 'x' \"x\" @'x' ```x``` // x").split() == ["a"]
    assert kql.strip_noise("a 'unterminated").startswith("a ")
    assert kql.strip_noise("T | where Msg == 'TimeGenerated'").count("TimeGenerated") == 0


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("search *", "`search`"),
        ("T | union table('x')", "`table()`"),
        ("workspace('w').T", "`workspace()`"),
        ("cluster('c').database('d').T", "`cluster()`"),
        ("externaldata (a:string) [h'x']", "`externaldata`"),
        ("evaluate sql_request('a', 'b')", "`sql_request`"),
        ("T | evaluate hint.x=1 http_request('u')", "`http_request`"),
    ],
)
def test_forbidden_construct_sentinel(text, found):
    assert kql.forbidden_construct(kql.tokenize(text), adx=False) == found


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("SEARCH *", "`search`"),
        ("T | Find 'x'", "`find`"),
        ("T | union TABLE('x')", "`table()`"),
        ("Workspace('w').T", "`workspace()`"),
        ("CLUSTER('c').database('d').T", "`cluster()`"),
        ("ExternalData (a:string) [h'x']", "`externaldata`"),
        ("evaluate Sql_Request('a', 'b')", "`sql_request`"),
        ("T | evaluate HTTP_REQUEST('u')", "`http_request`"),
        ("T | evaluate PYTHON(typeof(*), 'x')", "`evaluate python()`"),
        ("T | evaluate hint.x=1 R(typeof(*), 'x')", "`evaluate r()`"),
    ],
)
def test_forbidden_construct_ignores_case(text, found):
    assert kql.forbidden_construct(kql.tokenize(text), adx=False) == found


@pytest.mark.parametrize(
    "text", ["CLUSTER('c').T", "External_Table('T')", "ExternalData(a:string)[h'x']"]
)
def test_adx_blocks_case_variants(text):
    with pytest.raises(ConfigurationError, match="per GB scanned"):
        kql.reject_adx_constructs(text)


@pytest.mark.parametrize("plugin", sorted(kql.BLOCKED_PLUGINS))
@pytest.mark.parametrize("case", [str, str.upper, str.title])
def test_blocked_plugins_are_refused_for_both_targets(plugin, case):
    text = f"T | evaluate {case(plugin)}('x')"
    for adx in (False, True):
        assert kql.forbidden_construct(kql.tokenize(text), adx=adx) == f"`{plugin}`"
    with pytest.raises(ConfigurationError, match="per GB scanned"):
        kql.reject_adx_constructs(text)


@pytest.mark.parametrize(
    "text",
    [
        "T | where Msg == 'search * workspace(x) cluster(y)'",
        "T // find table(x)\n| take 1",
        "T | project ['search'], tablename, clusters",
        "T | evaluate bag_unpack(Props)",
        "T | extend table = 1",  # `table` without a call is just a name
    ],
)
def test_forbidden_construct_not_found(text):
    assert kql.forbidden_construct(kql.tokenize(text), adx=False) is None


def test_adx_only_blocks_data_lake_escape_hatches():
    # search, find, table() and database() are ordinary ADX; cluster() reaches the lake.
    for ok in ["search *", "find 'x'", "table('T')", "database('d').T", "T | take 1"]:
        kql.reject_adx_constructs(ok)
    for bad in [
        "cluster('c').database('d').T",
        "external_table('T')",
        "externaldata(a:string)[h'x']",
        "T | evaluate sql_request('a', 'b')",
        ".show tables | evaluate http_request('u')",
    ]:
        with pytest.raises(ConfigurationError, match="per GB scanned"):
            kql.reject_adx_constructs(bad)
    kql.reject_adx_constructs("T | where Msg == 'cluster(\"x\")' // external_table('T')")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("0x1F", [("num", "0x1F")]),
        ("1e3", [("num", "1e3")]),
        ("5min", [("num", "5min")]),
        ("1d", [("num", "1d")]),
        ("30ms", [("num", "30ms")]),
        ("1.5 x", [("num", "1.5"), ("id", "x")]),
    ],
)
def test_number_literals(text, expected):
    assert _texts(text) == expected


@pytest.mark.parametrize("text", ["10AuxT", "1.5AuxT", "0x1FAuxT", "10mAuxT", "5minutesx", "1_a"])
def test_identifier_glued_to_a_number_is_refused(text):
    with pytest.raises(ConfigurationError, match=rf"ambiguous number literal \({text}\), so it"):
        kql.tokenize(text)


GUID = "74be27de-1e4e-49d9-b579-fe0b331d3642"


@pytest.mark.parametrize(
    ("literal", "body"),
    [
        ("datetime(2026-01-01T00:00:00Z)", "2026-01-01T00:00:00Z"),
        ("datetime(2026-01-01)", "2026-01-01"),
        ("datetime(2026-01-01T12:30Z)", "2026-01-01T12:30Z"),
        ("datetime(2026-01-01T12:30:00.123Z)", "2026-01-01T12:30:00.123Z"),
        ("datetime(2026-01-01 12:30:00)", "2026-01-01 12:30:00"),
        ("datetime(2026-01-01 12:30:00Z)", "2026-01-01 12:30:00Z"),
        ("datetime(2026-01-01T00:00:00+01:00)", "2026-01-01T00:00:00+01:00"),
        ("datetime(2026-01-01T00:00:00-05:30)", "2026-01-01T00:00:00-05:30"),
        (f"guid({GUID})", GUID),
        ("guid(00000000-0000-0000-0000-000000000000)", "00000000-0000-0000-0000-000000000000"),
        ("guid(1E4E1E4E-1E4E-1E4E-1E4E-1E4E1E4E1E4E)", "1E4E1E4E-1E4E-1E4E-1E4E-1E4E1E4E1E4E"),
    ],
)
def test_unquoted_datetime_and_guid_literals(literal, body):
    name = literal.split("(")[0]
    expected = [("id", name), ("p", "("), ("str", body), ("p", ")")]
    assert _texts(literal) == expected
    assert _texts(f'{name}("{body}")') == expected  # the same tokens as the quoted form
    assert kql.tokenize(literal)[2].raw == f'"{body}"'


def test_unquoted_literal_in_a_query():
    tokens = _texts(
        "T | where A > datetime(2026-01-01T00:00:00Z)"
        " and B between (datetime(2026-01-01) .. datetime(2026-01-02T12:30:00.123Z))"
        f" and C == guid({GUID}) | take 1"
    )
    assert [text for kind, text in tokens if kind == "id"] == [
        *("T", "where", "A", "datetime", "and", "B", "between", "datetime", "datetime"),
        *("and", "C", "guid", "take"),
    ]
    assert [text for kind, text in tokens if kind == "str"] == [
        "2026-01-01T00:00:00Z",
        "2026-01-01",
        "2026-01-02T12:30:00.123Z",
        GUID,
    ]
    assert [text for kind, text in tokens if kind == "num"] == ["1"]


def test_unquoted_literal_keeps_the_rest_of_the_query_visible():
    tokens = kql.tokenize("datetime(2026-01-01T00:00:00Z) | union BasicTable")
    assert [t.text for t in tokens][-3:] == ["|", "union", "BasicTable"]
    assert tokens[-1].kind == "id" and not tokens[-1].quoted


def test_unquoted_literal_may_have_blanks_before_the_parenthesis_only():
    tokens = kql.tokenize("x datetime \t(2026-01-01T00:00:00Z)")
    assert [(t.text, t.spaced) for t in tokens] == [
        ("x", False),
        ("datetime", True),
        ("(", True),
        ("2026-01-01T00:00:00Z", False),
        (")", False),
    ]


@pytest.mark.parametrize(
    "text",
    [
        "datetime(2026-01-01Tfoo)",  # trailing junk
        "datetime(2026-01-01T00:00:00Zx)",
        "datetime(2026-01-01T00:00:00Z Aux_CL)",  # a table name in the body
        "datetime(2026-01-01TAux_CL)",
        "datetime(2026-01-01T00:00:00Z",  # unclosed
        "datetime(2026-01-01T00:00:00Z]",
        "datetime((2026-01-01T00:00:00Z))",  # nested parentheses
        "datetime( 2026-01-01T00:00:00Z)",  # blanks inside
        "datetime(2026-01-01T00:00:00Z )",
        "datetime(/*c*/2026-01-01T00:00:00Z)",
        "datetime(2026-01-01Z)",  # a zone needs a time
        "datetime(2026-01-01T00:00:00+0100)",
        "datetime(2026-01-01T00:00:00Z, 1)",
        "DateTime(2026-01-01T00:00:00Z)",
        "xdatetime(2026-01-01T00:00:00Z)",  # one identifier, not the name datetime
        "5datetime(2026-01-01T00:00:00Z)",  # glued to a number
        "1.5guid(" + GUID + ")",
        "guid(74be27de-xyz)",
        f"guid({GUID}0)",
        f"guid({GUID[:-1]})",
        f"guid({GUID.replace('-', '')})",
        f"guid({GUID.upper().replace('E', 'G')})",
        f"guid(({GUID}))",
        f"guid({GUID}, 1)",
        f"Guid({GUID})",
        f"toguid({GUID})",
        f"guid\n({GUID})",
        "time(2026-01-01T00:00:00Z)",
        "timespan(2026-01-01T00:00:00Z)",
        "dynamic(2026-01-01T00:00:00Z)",
        "print 2026-01-01T00:00:00Z",
        "print 74be27de-1e4e-49d9-b579-fe0b331d3642",
        "1d2x",
    ],
)
def test_unquoted_literal_that_does_not_match_in_full_is_refused(text):
    with pytest.raises(
        ConfigurationError, match=r"ambiguous number literal \(.+\), so it.*not sent"
    ):
        kql.tokenize(text)


@pytest.mark.parametrize(
    "text",
    [
        "T | where a == datetime(2024-01-01 //) | take 1\n) | join AuxT on a",
        "T | where a == datetime(2024-01-01 | x)",
        "T | where a == datetime(2024-01-01 'x')",
        "T | where a == datetime(2024-01-01;x)",
        "datetime(\n2026-01-01T00:00:00Z)",
        "print datetime(1 ```);\nAux_CL | take 1;\nprint 1 //```)",
        "print datetime (1 ```);\nAux_CL | take 1;\nprint 1 //```)",
        "print guid(1 ~~~);\nAux_CL | take 1;\nprint 1 //~~~)",
        "print datetime(1\n)",
        "print guid(x\n| y)",
    ],
)
def test_a_literal_like_body_that_could_hide_code_is_refused(text):
    with pytest.raises(ConfigurationError, match="cannot be analysed safely"):
        kql.tokenize(text)


@pytest.mark.parametrize(
    "text",
    [
        'datetime("2024-01-01T00:00:00Z")',
        "datetime('2024;01|01')",
        'datetime(@"2024")',
        "guid('74be27de-1e4e-49d9-b579-fe0b331d3642')",
        "datetime(x)",
        "datetime (AuxT)",
    ],
)
def test_a_plain_string_or_name_in_a_literal_call_is_scanned_as_code(text):
    kql.tokenize(text)
    kql.strip_noise(text)


def test_a_call_through_a_name_is_found_even_when_the_brackets_read_as_an_index():
    for text in [
        "T | union kind=outer ['cluster']('c').database('d').T",
        "T | extend a = x['cluster']('c')",
        "T | extend a = dynamic(['cluster']('c'))",
    ]:
        tokens = kql.tokenize(text)
        assert "escaped name" in (kql.forbidden_construct(tokens, adx=True) or ""), text
        with pytest.raises(ConfigurationError, match="per GB scanned"):
            kql.reject_adx_constructs(text)
    assert "escaped name" in kql.forbidden_construct(
        kql.tokenize("T | join kind=inner ['table']('x') on a"), adx=False
    )
    for ok in [
        "T | extend a = Props['cluster'], b = dynamic(['cluster'])",
        "datatable(a:string)['cluster'] | where b > datetime(2024-01-01T00:00:00Z)",
    ]:
        kql.reject_adx_constructs(ok)


def test_keywords_are_case_sensitive_for_allowing():
    tokens = kql.tokenize("print Print")
    assert tokens[0].is_kw("print")
    assert not tokens[1].is_kw("print")


def test_forbidden_construct_through_escaped_names():
    for text in ["['table']('x')", "T | union ['cluster']('c')", "[\"workspace\"]('w').T"]:
        found = kql.forbidden_construct(kql.tokenize(text), adx=False)
        assert found and "escaped name" in found
    assert kql.forbidden_construct(kql.tokenize("['cluster']('c').T"), adx=True)
    assert (
        kql.forbidden_construct(kql.tokenize("T | project ['table'], ['a b']"), adx=False) is None
    )


@pytest.mark.parametrize(
    "char", ["\x00", "\x08", "\x0b", "\x0c", "\x1f", "\x7f", "\x85", "\x9f", "\u2028", "\u2029"]
)
def test_control_characters_refused_everywhere(char):
    for text in [f"T{char}| take 1", f"T // c{char}x", f"T | where a == 'x{char}y'"]:
        with pytest.raises(ConfigurationError, match="control or line-separator"):
            kql.tokenize(text)


def test_evaluate_python_and_r_blocked_only_as_plugins():
    for text in ["T | evaluate python(typeof(*), 'c')", "T | evaluate hint.a=1 r(typeof(*), 'c')"]:
        assert kql.forbidden_construct(kql.tokenize(text), adx=True)
    assert (
        kql.forbidden_construct(kql.tokenize("T | project r, python | where r > 1"), adx=True)
        is None
    )


def test_arg_source_end():
    def end(text):
        return kql.arg_source_end(kql.tokenize(text), 0)

    assert end('arg("").Resources') == 5
    assert end("arg('').resourcecontainers | take 1") == 5
    for bad in [
        'arg("x").Resources',
        'arg("").Nope',
        'arg("")',
        'arg(@"").Resources',
        'ARG("").Resources',
    ]:
        assert end(bad) is None


def test_arg_is_only_forbidden_for_sentinel_outside_the_exact_form():
    ok = kql.tokenize('arg("").Resources | take 1')
    assert kql.forbidden_construct(ok, adx=False) is None
    bad = kql.tokenize('arg("x").Resources')
    assert "arg()" in kql.forbidden_construct(bad, adx=False)
    # ADX is unchanged: arg() is not special there
    assert kql.forbidden_construct(bad, adx=True) is None


def _describe(text):
    """Render the tokens of ``text`` as one line, or ``error: <message>``.

    A token is ``[_][q]kind:"text"``: ``_`` if whitespace came before it, ``q`` for an escaped
    name. A string token adds ``=`` and its raw literal with the text replaced by ``_``.
    """
    try:
        tokens = kql.tokenize(text)
    except ConfigurationError as exc:
        return f"error: {exc}"
    return " ".join(
        f"{'_' if t.spaced else ''}{'q' if t.quoted else ''}{t.kind}:{json.dumps(t.text)}"
        + (f"={t.raw.replace(t.text, '_', 1) if t.text else t.raw}" if t.raw else "")
        for t in tokens
    )


def test_tokenize_output_is_unchanged():
    # What `tokenize` returned for each input when the snapshot was taken: a refactor of the
    # tokenizer must keep every token and every error message.
    for text, expected in _CORPUS:
        assert _describe(text) == expected, text


_CORPUS = [
    (
        'print "a // b | union *"',
        'id:"print" _str:"a // b | union *"="_"',
    ),
    (
        'print @"C:\\"',
        'id:"print" _str:"C:\\\\"=@"_"',
    ),
    (
        "print ```multi\nline \" ' //```",
        'id:"print" _str:"multi\\nline \\" \' //"=```_```',
    ),
    (
        'print @"C:\\" ; Aux_CL ; print @"x"',
        ('id:"print" _str:"C:\\\\"=@"_" _p:";" _id:"Aux_CL" _p:";" _id:"print" _str:"x"=@"_"'),
    ),
    (
        '[\'My Table\'] | project ["A b"], x["key"]',
        ('qid:"My Table" _p:"|" _id:"project" _qid:"A b" p:"," _id:"x" p:"[" str:"key"="_" p:"]"'),
    ),
    (
        "['A'] | take 1",
        'qid:"A" _p:"|" _id:"take" _num:"1"',
    ),
    (
        "T | project ['A']",
        'id:"T" _p:"|" _id:"project" _qid:"A"',
    ),
    (
        "T | where ['A'] == 1",
        'id:"T" _p:"|" _id:"where" _qid:"A" _p:"=" p:"=" _num:"1"',
    ),
    (
        "union ['A']",
        'id:"union" _qid:"A"',
    ),
    (
        "union T, ['A']",
        'id:"union" _id:"T" p:"," _qid:"A"',
    ),
    (
        "T | join (['A'] | take 1) on x",
        (
            'id:"T" _p:"|" _id:"join" _p:"(" qid:"A" _p:"|" _id:"take" _num:"1" p:")" '
            '_id:"on" _id:"x"'
        ),
    ),
    (
        "let x = ['A']; x",
        'id:"let" _id:"x" _p:"=" _qid:"A" p:";" _id:"x"',
    ),
    (
        "T | extend ['A'] = 1",
        'id:"T" _p:"|" _id:"extend" _qid:"A" _p:"=" _num:"1"',
    ),
    (
        "T | extend b = dynamic(1) | union ['A']",
        (
            'id:"T" _p:"|" _id:"extend" _id:"b" _p:"=" _id:"dynamic" p:"(" num:"1" p:")" '
            '_p:"|" _id:"union" _qid:"A"'
        ),
    ),
    (
        "T | extend b = dynamic(1 | union ['A'])",
        (
            'id:"T" _p:"|" _id:"extend" _id:"b" _p:"=" _id:"dynamic" p:"(" num:"1" _p:"|" '
            '_id:"union" _qid:"A" p:")"'
        ),
    ),
    (
        "x.['A']",
        'id:"x" p:"." qid:"A"',
    ),
    (
        "print dynamic([toscalar(['A'] | count)])",
        (
            'id:"print" _id:"dynamic" p:"(" p:"[" id:"toscalar" p:"(" qid:"A" _p:"|" '
            '_id:"count" p:")" p:"]" p:")"'
        ),
    ),
    (
        "print dynamic([(['A'] | count)])",
        ('id:"print" _id:"dynamic" p:"(" p:"[" p:"(" qid:"A" _p:"|" _id:"count" p:")" p:"]" p:")"'),
    ),
    (
        "print dynamic([1, (['A'])])",
        ('id:"print" _id:"dynamic" p:"(" p:"[" num:"1" p:"," _p:"(" qid:"A" p:")" p:"]" p:")"'),
    ),
    (
        "union withsource=dynamic ((['A']))",
        ('id:"union" _id:"withsource" p:"=" id:"dynamic" _p:"(" p:"(" qid:"A" p:")" p:")"'),
    ),
    (
        "union withsource=dynamic (['A'])",
        'id:"union" _id:"withsource" p:"=" id:"dynamic" _p:"(" qid:"A" p:")"',
    ),
    (
        "T | join kind=inner hint.remote=dynamic (['A']) on x",
        (
            'id:"T" _p:"|" _id:"join" _id:"kind" p:"=" id:"inner" _id:"hint" p:"." '
            'id:"remote" p:"=" id:"dynamic" _p:"(" qid:"A" p:")" _id:"on" _id:"x"'
        ),
    ),
    (
        "T | extend a = x.dynamic(['A'])",
        (
            'id:"T" _p:"|" _id:"extend" _id:"a" _p:"=" _id:"x" p:"." id:"dynamic" p:"(" '
            'qid:"A" p:")"'
        ),
    ),
    (
        "T | join kind=inner ['A'] on x",
        'id:"T" _p:"|" _id:"join" _id:"kind" p:"=" id:"inner" _qid:"A" _id:"on" _id:"x"',
    ),
    (
        "T | join kind=inner hint.remote=left ['A'] on x",
        (
            'id:"T" _p:"|" _id:"join" _id:"kind" p:"=" id:"inner" _id:"hint" p:"." '
            'id:"remote" p:"=" id:"left" _qid:"A" _id:"on" _id:"x"'
        ),
    ),
    (
        "T | join hint.num_partitions=5 hint.remote=left ['A'] on x",
        (
            'id:"T" _p:"|" _id:"join" _id:"hint" p:"." id:"num_partitions" p:"=" num:"5" '
            '_id:"hint" p:"." id:"remote" p:"=" id:"left" _qid:"A" _id:"on" _id:"x"'
        ),
    ),
    (
        "union kind=outer ['A']",
        'id:"union" _id:"kind" p:"=" id:"outer" _qid:"A"',
    ),
    (
        "union isfuzzy=true withsource=S ['A'], ['B']",
        (
            'id:"union" _id:"isfuzzy" p:"=" id:"true" _id:"withsource" p:"=" id:"S" '
            '_qid:"A" p:"," _qid:"B"'
        ),
    ),
    (
        "T | union kind=outer ['A']",
        'id:"T" _p:"|" _id:"union" _id:"kind" p:"=" id:"outer" _qid:"A"',
    ),
    (
        "T | extend a = p['A']",
        'id:"T" _p:"|" _id:"extend" _id:"a" _p:"=" _id:"p" p:"[" str:"A"=\'_\' p:"]"',
    ),
    (
        "T | where a == p['A']",
        'id:"T" _p:"|" _id:"where" _id:"a" _p:"=" p:"=" _id:"p" p:"[" str:"A"=\'_\' p:"]"',
    ),
    (
        "x['A']",
        'id:"x" p:"[" str:"A"=\'_\' p:"]"',
    ),
    (
        "x ['A']",
        'id:"x" _p:"[" str:"A"=\'_\' p:"]"',
    ),
    (
        "x['b']['A']",
        'id:"x" p:"[" str:"b"=\'_\' p:"]" p:"[" str:"A"=\'_\' p:"]"',
    ),
    (
        "x.y['A']",
        'id:"x" p:"." id:"y" p:"[" str:"A"=\'_\' p:"]"',
    ),
    (
        "f(x)['A']",
        'id:"f" p:"(" id:"x" p:")" p:"[" str:"A"=\'_\' p:"]"',
    ),
    (
        "dynamic(1)['A']",
        'id:"dynamic" p:"(" num:"1" p:")" p:"[" str:"A"=\'_\' p:"]"',
    ),
    (
        "datatable(a:string)['A']",
        'id:"datatable" p:"(" id:"a" p:":" id:"string" p:")" p:"[" str:"A"=\'_\' p:"]"',
    ),
    (
        "dynamic(['A'])",
        'id:"dynamic" p:"(" p:"[" str:"A"=\'_\' p:"]" p:")"',
    ),
    (
        "dynamic([['A'], ['B']])",
        (
            'id:"dynamic" p:"(" p:"[" p:"[" str:"A"=\'_\' p:"]" p:"," _p:"[" str:"B"=\'_\' '
            'p:"]" p:"]" p:")"'
        ),
    ),
    (
        "dynamic({'k': ['A']})",
        ('id:"dynamic" p:"(" p:"{" str:"k"=\'_\' p:":" _p:"[" str:"A"=\'_\' p:"]" p:"}" p:")"'),
    ),
    (
        "T | extend b = tostring(p['A'])",
        (
            'id:"T" _p:"|" _id:"extend" _id:"b" _p:"=" _id:"tostring" p:"(" id:"p" p:"[" '
            'str:"A"=\'_\' p:"]" p:")"'
        ),
    ),
    (
        "['B' '']",
        (
            "error: An escaped name written as several adjacent strings cannot be analysed "
            "safely, so the query was not sent. Write it as one string."
        ),
    ),
    (
        "['B''']",
        (
            "error: An escaped name written as several adjacent strings cannot be analysed "
            "safely, so the query was not sent. Write it as one string."
        ),
    ),
    (
        "print toscalar(['B' ''] | count)",
        (
            "error: An escaped name written as several adjacent strings cannot be analysed "
            "safely, so the query was not sent. Write it as one string."
        ),
    ),
    (
        "x['A' 'B']",
        'id:"x" p:"[" str:"A"=\'_\' _str:"B"=\'_\' p:"]"',
    ),
    (
        "dynamic(['A' 'B'])",
        'id:"dynamic" p:"(" p:"[" str:"A"=\'_\' _str:"B"=\'_\' p:"]" p:")"',
    ),
    (
        "T | extend a = Props['A' 'B']",
        (
            'id:"T" _p:"|" _id:"extend" _id:"a" _p:"=" _id:"Props" p:"[" str:"A"=\'_\' '
            '_str:"B"=\'_\' p:"]"'
        ),
    ),
    (
        "T | where ['a\\b'] == 1",
        (
            "error: The escaped name ['a\\\\b'] cannot be analysed safely, so the query was "
            "not sent."
        ),
    ),
    (
        "T | where [''] == 1",
        ("error: The escaped name [''] cannot be analysed safely, so the query was not sent."),
    ),
    (
        "union T, ['']",
        ("error: The escaped name [''] cannot be analysed safely, so the query was not sent."),
    ),
    (
        '@h"x"',
        (
            "error: The KQL contains an unterminated string literal at offset 0, so it "
            "cannot be analysed safely (quoted strings may not span lines). The query was "
            "not sent."
        ),
    ),
    (
        'h"open',
        (
            "error: The KQL contains an unterminated string literal at offset 1, so it "
            "cannot be analysed safely (quoted strings may not span lines). The query was "
            "not sent."
        ),
    ),
    (
        "h@'open",
        (
            "error: The KQL contains an unterminated string literal at offset 1, so it "
            "cannot be analysed safely (quoted strings may not span lines). The query was "
            "not sent."
        ),
    ),
    (
        'print h@"C:\\"; Aux_CL | take 1; print h@"x"',
        (
            'id:"print" _str:"C:\\\\"=h@"_" p:";" _id:"Aux_CL" _p:"|" _id:"take" _num:"1" '
            'p:";" _id:"print" _str:"x"=h@"_"'
        ),
    ),
    (
        'print h"a\\"b"; Aux_CL',
        'id:"print" _str:"a\\\\\\"b"=h"_" p:";" _id:"Aux_CL"',
    ),
    (
        "print é",
        (
            "error: The KQL contains an unexpected character (U+00E9) at offset 6, so it "
            "cannot be analysed safely. Only printable ASCII is allowed outside strings "
            "and comments. The query was not sent."
        ),
    ),
    (
        "print \x00",
        (
            "error: The KQL contains a control or line-separator character (U+0000) at "
            "offset 6, so it cannot be analysed safely. The query was not sent."
        ),
    ),
    (
        "T // c\x85 U",
        (
            "error: The KQL contains a control or line-separator character (U+0085) at "
            "offset 6, so it cannot be analysed safely. The query was not sent."
        ),
    ),
    (
        "T | where Name == 'café'",
        'id:"T" _p:"|" _id:"where" _id:"Name" _p:"=" p:"=" _str:"caf\\u00e9"=\'_\'',
    ),
    (
        'T | where Name == "café"',
        'id:"T" _p:"|" _id:"where" _id:"Name" _p:"=" p:"=" _str:"caf\\u00e9"="_"',
    ),
    (
        "T | where Name == @'café'",
        'id:"T" _p:"|" _id:"where" _id:"Name" _p:"=" p:"=" _str:"caf\\u00e9"=@\'_\'',
    ),
    (
        "T | where Name == h'café'",
        'id:"T" _p:"|" _id:"where" _id:"Name" _p:"=" p:"=" _str:"caf\\u00e9"=h\'_\'',
    ),
    (
        'T | where Name == """café"""',
        (
            'id:"T" _p:"|" _id:"where" _id:"Name" _p:"=" p:"=" _str:""="" '
            'str:"caf\\u00e9"="_" str:""=""'
        ),
    ),
    (
        "T | where Name == ```café```",
        'id:"T" _p:"|" _id:"where" _id:"Name" _p:"=" p:"=" _str:"caf\\u00e9"=```_```',
    ),
    (
        "T | where Name == '中文' // é",
        'id:"T" _p:"|" _id:"where" _id:"Name" _p:"=" p:"=" _str:"\\u4e2d\\u6587"=\'_\'',
    ),
    (
        "T | where café == 1",
        (
            "error: The KQL contains an unexpected character (U+00E9) at offset 13, so it "
            "cannot be analysed safely. Only printable ASCII is allowed outside strings "
            "and comments. The query was not sent."
        ),
    ),
    (
        "T | take 1é",
        (
            "error: The KQL contains an unexpected character (U+00E9) at offset 10, so it "
            "cannot be analysed safely. Only printable ASCII is allowed outside strings "
            "and comments. The query was not sent."
        ),
    ),
    (
        "CLUSTER('c').T",
        'id:"CLUSTER" p:"(" str:"c"=\'_\' p:")" p:"." id:"T"',
    ),
    (
        "T | evaluate ",
        'id:"T" _p:"|" _id:"evaluate"',
    ),
    (
        "('x')",
        'p:"(" str:"x"=\'_\' p:")"',
    ),
    (
        "T | where Msg == 'search * workspace(x) cluster(y)'",
        (
            'id:"T" _p:"|" _id:"where" _id:"Msg" _p:"=" p:"=" _str:"search * workspace(x) '
            "cluster(y)\"='_'"
        ),
    ),
    (
        "T // find table(x)\n| take 1",
        'id:"T" _p:"|" _id:"take" _num:"1"',
    ),
    (
        "T | project ['search'], tablename, clusters",
        ('id:"T" _p:"|" _id:"project" _qid:"search" p:"," _id:"tablename" p:"," _id:"clusters"'),
    ),
    (
        "T | evaluate bag_unpack(Props)",
        'id:"T" _p:"|" _id:"evaluate" _id:"bag_unpack" p:"(" id:"Props" p:")"',
    ),
    (
        "T | extend table = 1",
        'id:"T" _p:"|" _id:"extend" _id:"table" _p:"=" _num:"1"',
    ),
    (
        "search *",
        'id:"search" _p:"*"',
    ),
    (
        "cluster('c').database('d').T",
        (
            'id:"cluster" p:"(" str:"c"=\'_\' p:")" p:"." id:"database" p:"(" str:"d"=\'_\' '
            'p:")" p:"." id:"T"'
        ),
    ),
    (
        "T | evaluate sql_request('a', 'b')",
        (
            'id:"T" _p:"|" _id:"evaluate" _id:"sql_request" p:"(" str:"a"=\'_\' p:"," '
            '_str:"b"=\'_\' p:")"'
        ),
    ),
    (
        ".show tables | evaluate http_request('u')",
        (
            'p:"." id:"show" _id:"tables" _p:"|" _id:"evaluate" _id:"http_request" p:"(" '
            'str:"u"=\'_\' p:")"'
        ),
    ),
    (
        "T | where Msg == 'cluster(\"x\")' // external_table('T')",
        'id:"T" _p:"|" _id:"where" _id:"Msg" _p:"=" p:"=" _str:"cluster(\\"x\\")"=\'_\'',
    ),
    (
        "10AuxT",
        (
            "error: The KQL contains an ambiguous number literal (10AuxT), so it cannot be "
            "analysed safely. The query was not sent."
        ),
    ),
    (
        "1.5AuxT",
        (
            "error: The KQL contains an ambiguous number literal (1.5AuxT), so it cannot "
            "be analysed safely. The query was not sent."
        ),
    ),
    (
        "0x1FAuxT",
        (
            "error: The KQL contains an ambiguous number literal (0x1FAuxT), so it cannot "
            "be analysed safely. The query was not sent."
        ),
    ),
    (
        "datetime(2026-01-01T00:00:00Z) | union BasicTable",
        (
            'id:"datetime" p:"(" str:"2026-01-01T00:00:00Z"="_" p:")" _p:"|" _id:"union" '
            '_id:"BasicTable"'
        ),
    ),
    (
        "x datetime \t(2026-01-01T00:00:00Z)",
        'id:"x" _id:"datetime" _p:"(" str:"2026-01-01T00:00:00Z"="_" p:")"',
    ),
    (
        "T | where a == datetime(2024-01-01 //) | take 1\n) | join AuxT on a",
        (
            "error: The KQL contains a `datetime(...)` whose contents cannot be analysed "
            "safely (offset 23). The query was not sent."
        ),
    ),
    (
        "T | where a == datetime(2024-01-01 | x)",
        (
            "error: The KQL contains a `datetime(...)` whose contents cannot be analysed "
            "safely (offset 23). The query was not sent."
        ),
    ),
    (
        "T | where a == datetime(2024-01-01 'x')",
        (
            "error: The KQL contains a `datetime(...)` whose contents cannot be analysed "
            "safely (offset 23). The query was not sent."
        ),
    ),
    (
        "datetime(x)",
        'id:"datetime" p:"(" id:"x" p:")"',
    ),
    (
        "datetime (AuxT)",
        'id:"datetime" _p:"(" id:"AuxT" p:")"',
    ),
    (
        "T | union kind=outer ['cluster']('c').database('d').T",
        (
            'id:"T" _p:"|" _id:"union" _id:"kind" p:"=" id:"outer" _qid:"cluster" p:"(" '
            'str:"c"=\'_\' p:")" p:"." id:"database" p:"(" str:"d"=\'_\' p:")" p:"." id:"T"'
        ),
    ),
    (
        "T | extend a = x['cluster']('c')",
        (
            'id:"T" _p:"|" _id:"extend" _id:"a" _p:"=" _id:"x" p:"[" str:"cluster"=\'_\' '
            'p:"]" p:"(" str:"c"=\'_\' p:")"'
        ),
    ),
    (
        "T | extend a = dynamic(['cluster']('c'))",
        (
            'id:"T" _p:"|" _id:"extend" _id:"a" _p:"=" _id:"dynamic" p:"(" p:"[" '
            'str:"cluster"=\'_\' p:"]" p:"(" str:"c"=\'_\' p:")" p:")"'
        ),
    ),
    (
        "T | extend a = Props['cluster'], b = dynamic(['cluster'])",
        (
            'id:"T" _p:"|" _id:"extend" _id:"a" _p:"=" _id:"Props" p:"[" str:"cluster"=\'_\' '
            'p:"]" p:"," _id:"b" _p:"=" _id:"dynamic" p:"(" p:"[" str:"cluster"=\'_\' p:"]" '
            'p:")"'
        ),
    ),
    (
        ("datatable(a:string)['cluster'] | where b > datetime(2024-01-01T00:00:00Z)"),
        (
            'id:"datatable" p:"(" id:"a" p:":" id:"string" p:")" p:"[" str:"cluster"=\'_\' '
            'p:"]" _p:"|" _id:"where" _id:"b" _p:">" _id:"datetime" p:"(" '
            'str:"2024-01-01T00:00:00Z"="_" p:")"'
        ),
    ),
    (
        "['table']('x')",
        'qid:"table" p:"(" str:"x"=\'_\' p:")"',
    ),
    (
        "T | union ['cluster']('c')",
        'id:"T" _p:"|" _id:"union" _qid:"cluster" p:"(" str:"c"=\'_\' p:")"',
    ),
    (
        "[\"workspace\"]('w').T",
        'qid:"workspace" p:"(" str:"w"=\'_\' p:")" p:"." id:"T"',
    ),
    (
        "T | evaluate python(typeof(*), 'c')",
        (
            'id:"T" _p:"|" _id:"evaluate" _id:"python" p:"(" id:"typeof" p:"(" p:"*" p:")" '
            'p:"," _str:"c"=\'_\' p:")"'
        ),
    ),
    (
        "T | evaluate hint.a=1 r(typeof(*), 'c')",
        (
            'id:"T" _p:"|" _id:"evaluate" _id:"hint" p:"." id:"a" p:"=" num:"1" _id:"r" '
            'p:"(" id:"typeof" p:"(" p:"*" p:")" p:"," _str:"c"=\'_\' p:")"'
        ),
    ),
    (
        'arg("").Resources | take 1',
        'id:"arg" p:"(" str:""="" p:")" p:"." id:"Resources" _p:"|" _id:"take" _num:"1"',
    ),
    (
        "arg()",
        'id:"arg" p:"(" p:")"',
    ),
    (
        "T | where a == 'x' // c\n| take 5",
        (
            'id:"T" _p:"|" _id:"where" _id:"a" _p:"=" p:"=" _str:"x"=\'_\' _p:"|" _id:"take" '
            '_num:"5"'
        ),
    ),
    (
        'h"obfuscated"',
        'str:"obfuscated"=h"_"',
    ),
    (
        'h@"C:\\"',
        'str:"C:\\\\"=h@"_"',
    ),
    (
        "it''s",
        'id:"it" str:""=\'\' id:"s"',
    ),
    (
        'h"a\\"b"',
        'str:"a\\\\\\"b"=h"_"',
    ),
    (
        'hh"x"',
        'id:"hh" str:"x"="_"',
    ),
    (
        "5h 'x'",
        'num:"5h" _str:"x"=\'_\'',
    ),
    (
        "T | union table('x')",
        'id:"T" _p:"|" _id:"union" _id:"table" p:"(" str:"x"=\'_\' p:")"',
    ),
    (
        "externaldata (a:string) [h'x']",
        ('id:"externaldata" _p:"(" id:"a" p:":" id:"string" p:")" _p:"[" str:"x"=h\'_\' p:"]"'),
    ),
    (
        "evaluate sql_request('a', 'b')",
        'id:"evaluate" _id:"sql_request" p:"(" str:"a"=\'_\' p:"," _str:"b"=\'_\' p:")"',
    ),
    (
        "T | evaluate hint.x=1 http_request('u')",
        (
            'id:"T" _p:"|" _id:"evaluate" _id:"hint" p:"." id:"x" p:"=" num:"1" '
            '_id:"http_request" p:"(" str:"u"=\'_\' p:")"'
        ),
    ),
    (
        "T | Find 'x'",
        'id:"T" _p:"|" _id:"Find" _str:"x"=\'_\'',
    ),
    (
        "`evaluate python()`",
        'p:"`" id:"evaluate" _id:"python" p:"(" p:")" p:"`"',
    ),
    (
        "0x1F",
        'num:"0x1F"',
    ),
    (
        "1.5 x",
        'num:"1.5" _id:"x"',
    ),
    (
        (
            "T | where A > datetime(2026-01-01T00:00:00Z) and B between "
            "(datetime(2026-01-01) .. datetime(2026-01-02T12:30:00.123Z)) and C == "
            "guid("
        ),
        (
            'id:"T" _p:"|" _id:"where" _id:"A" _p:">" _id:"datetime" p:"(" '
            'str:"2026-01-01T00:00:00Z"="_" p:")" _id:"and" _id:"B" _id:"between" _p:"(" '
            'id:"datetime" p:"(" str:"2026-01-01"="_" p:")" _p:"." p:"." _id:"datetime" '
            'p:"(" str:"2026-01-02T12:30:00.123Z"="_" p:")" p:")" _id:"and" _id:"C" _p:"=" '
            'p:"=" _id:"guid" p:"("'
        ),
    ),
    (
        "T | join kind=inner ['table']('x') on a",
        (
            'id:"T" _p:"|" _id:"join" _id:"kind" p:"=" id:"inner" _qid:"table" p:"(" '
            'str:"x"=\'_\' p:")" _id:"on" _id:"a"'
        ),
    ),
    (
        "T | project ['table'], ['a b']",
        'id:"T" _p:"|" _id:"project" _qid:"table" p:"," _qid:"a b"',
    ),
    (
        "T | project r, python | where r > 1",
        (
            'id:"T" _p:"|" _id:"project" _id:"r" p:"," _id:"python" _p:"|" _id:"where" '
            '_id:"r" _p:">" _num:"1"'
        ),
    ),
    (
        "a 'x' \"x\" @'x' ```x``` // x",
        'id:"a" _str:"x"=\'_\' _str:"x"="_" _str:"x"=@\'_\' _str:"x"=```_```',
    ),
    (
        "\\), so it",
        'p:"\\\\" p:")" p:"," _id:"so" _id:"it"',
    ),
    (
        "",
        "",
    ),
    (
        "let f = (x:string) { T | where a == x }; f('b') | take 1",
        (
            'id:"let" _id:"f" _p:"=" _p:"(" id:"x" p:":" id:"string" p:")" _p:"{" _id:"T" '
            '_p:"|" _id:"where" _id:"a" _p:"=" p:"=" _id:"x" _p:"}" p:";" _id:"f" p:"(" '
            'str:"b"=\'_\' p:")" _p:"|" _id:"take" _num:"1"'
        ),
    ),
    (
        ("T | where a in (dynamic([1, 2])) | summarize count() by bin(TimeGenerated, 1h)"),
        (
            'id:"T" _p:"|" _id:"where" _id:"a" _id:"in" _p:"(" id:"dynamic" p:"(" p:"[" '
            'num:"1" p:"," _num:"2" p:"]" p:")" p:")" _p:"|" _id:"summarize" _id:"count" '
            'p:"(" p:")" _id:"by" _id:"bin" p:"(" id:"TimeGenerated" p:"," _num:"1h" p:")"'
        ),
    ),
    (
        "T | extend d = dynamic({'a': [1, 'x']}) | project d['a'][1]",
        (
            'id:"T" _p:"|" _id:"extend" _id:"d" _p:"=" _id:"dynamic" p:"(" p:"{" '
            'str:"a"=\'_\' p:":" _p:"[" num:"1" p:"," _str:"x"=\'_\' p:"]" p:"}" p:")" _p:"|" '
            '_id:"project" _id:"d" p:"[" str:"a"=\'_\' p:"]" p:"[" num:"1" p:"]"'
        ),
    ),
    (
        "// head\nT /* not a comment */ | take 1",
        (
            '_id:"T" _p:"/" p:"*" _id:"not" _id:"a" _id:"comment" _p:"*" p:"/" _p:"|" '
            '_id:"take" _num:"1"'
        ),
    ),
    (
        'T\n| where x == "a""b"',
        'id:"T" _p:"|" _id:"where" _id:"x" _p:"=" p:"=" _str:"a"="_" str:"b"="_"',
    ),
    (
        "print dynamic(['A'])[0], toscalar(T | count)",
        (
            'id:"print" _id:"dynamic" p:"(" p:"[" str:"A"=\'_\' p:"]" p:")" p:"[" num:"0" '
            'p:"]" p:"," _id:"toscalar" p:"(" id:"T" _p:"|" _id:"count" p:")"'
        ),
    ),
    (
        "T | project-away ['a b'], c | where ['a b'] == 1",
        (
            'id:"T" _p:"|" _id:"project" p:"-" id:"away" _qid:"a b" p:"," _id:"c" _p:"|" '
            '_id:"where" _qid:"a b" _p:"=" p:"=" _num:"1"'
        ),
    ),
    (
        ".show tables",
        'p:"." id:"show" _id:"tables"',
    ),
    (
        "T | where a == 1.5e-3 and b == 0x1f and c == 5min",
        (
            'id:"T" _p:"|" _id:"where" _id:"a" _p:"=" p:"=" _num:"1.5e-3" _id:"and" '
            '_id:"b" _p:"=" p:"=" _num:"0x1f" _id:"and" _id:"c" _p:"=" p:"=" _num:"5min"'
        ),
    ),
    (
        "T | where x == '\\\\' | where y == 'a\\'b'",
        (
            'id:"T" _p:"|" _id:"where" _id:"x" _p:"=" p:"=" _str:"\\\\\\\\"=\'_\' _p:"|" '
            '_id:"where" _id:"y" _p:"=" p:"=" _str:"a\\\\\'b"=\'_\''
        ),
    ),
    (
        (
            "T | where a == datetime(2026-01-01T00:00:00Z) and b == "
            "guid(74be27de-1e4e-49d9-b579-fe0b331d3642)"
        ),
        (
            'id:"T" _p:"|" _id:"where" _id:"a" _p:"=" p:"=" _id:"datetime" p:"(" '
            'str:"2026-01-01T00:00:00Z"="_" p:")" _id:"and" _id:"b" _p:"=" p:"=" '
            '_id:"guid" p:"(" str:"74be27de-1e4e-49d9-b579-fe0b331d3642"="_" p:")"'
        ),
    ),
    (
        "T | where a == datetime (2026-01-01) // trailing",
        (
            'id:"T" _p:"|" _id:"where" _id:"a" _p:"=" p:"=" _id:"datetime" _p:"(" '
            'str:"2026-01-01"="_" p:")"'
        ),
    ),
    (
        "T | where a !in~ (['A'], 'b') | join kind=inner (['B']) on k",
        (
            'id:"T" _p:"|" _id:"where" _id:"a" _p:"!" id:"in" p:"~" _p:"(" qid:"A" p:"," '
            '_str:"b"=\'_\' p:")" _p:"|" _id:"join" _id:"kind" p:"=" id:"inner" _p:"(" '
            'qid:"B" p:")" _id:"on" _id:"k"'
        ),
    ),
    (
        "T | where {a} == [1, 2] | extend x = (['y'] | take 1)",
        (
            'id:"T" _p:"|" _id:"where" _p:"{" id:"a" p:"}" _p:"=" p:"=" _p:"[" num:"1" '
            'p:"," _num:"2" p:"]" _p:"|" _id:"extend" _id:"x" _p:"=" _p:"(" qid:"y" _p:"|" '
            '_id:"take" _num:"1" p:")"'
        ),
    ),
    (
        "print x = dynamic([['A'], [(['B'])]])",
        (
            'id:"print" _id:"x" _p:"=" _id:"dynamic" p:"(" p:"[" p:"[" str:"A"=\'_\' p:"]" '
            'p:"," _p:"[" p:"(" qid:"B" p:")" p:"]" p:"]" p:")"'
        ),
    ),
    (
        "T | summarize arg_max(a, *) by ['b c'], ['d']",
        (
            'id:"T" _p:"|" _id:"summarize" _id:"arg_max" p:"(" id:"a" p:"," _p:"*" p:")" '
            '_id:"by" _qid:"b c" p:"," _qid:"d"'
        ),
    ),
    (
        "datatable(a:string)['x', 'y'] | project ['a']",
        (
            'id:"datatable" p:"(" id:"a" p:":" id:"string" p:")" p:"[" str:"x"=\'_\' p:"," '
            '_str:"y"=\'_\' p:"]" _p:"|" _id:"project" _qid:"a"'
        ),
    ),
    (
        ("print guid(74be27de-1e4e-49d9-b579-fe0b331d3642), datetime(2026-01-01T00:00:00Z), 7d"),
        (
            'id:"print" _id:"guid" p:"(" str:"74be27de-1e4e-49d9-b579-fe0b331d3642"="_" '
            'p:")" p:"," _id:"datetime" p:"(" str:"2026-01-01T00:00:00Z"="_" p:")" p:"," '
            '_num:"7d"'
        ),
    ),
    (
        "x ['A'] ['B']",
        'id:"x" _p:"[" str:"A"=\'_\' p:"]" _p:"[" str:"B"=\'_\' p:"]"',
    ),
    (
        "T | where ['a'] > 1 and ['b'] < 2 | order by ['a'] asc",
        (
            'id:"T" _p:"|" _id:"where" _qid:"a" _p:">" _num:"1" _id:"and" _qid:"b" _p:"<" '
            '_num:"2" _p:"|" _id:"order" _id:"by" _qid:"a" _id:"asc"'
        ),
    ),
    (
        "T | evaluate pivot(['A'])",
        'id:"T" _p:"|" _id:"evaluate" _id:"pivot" p:"(" qid:"A" p:")"',
    ),
    (
        "T | where a == 'x' | where ['b']",
        (
            'id:"T" _p:"|" _id:"where" _id:"a" _p:"=" p:"=" _str:"x"=\'_\' _p:"|" '
            '_id:"where" _qid:"b"'
        ),
    ),
    (
        "[\n'A'\n]",
        'qid:"A"',
    ),
    (
        "T | where p['A'] == dynamic(['B'])['C'] | union ['D']",
        (
            'id:"T" _p:"|" _id:"where" _id:"p" p:"[" str:"A"=\'_\' p:"]" _p:"=" p:"=" '
            '_id:"dynamic" p:"(" p:"[" str:"B"=\'_\' p:"]" p:")" p:"[" str:"C"=\'_\' p:"]" '
            '_p:"|" _id:"union" _qid:"D"'
        ),
    ),
    (
        "print ~~~a~~~ , ```b```, h'x', H@\"y\"",
        (
            'id:"print" _str:"a"=~~~_~~~ _p:"," _str:"b"=```_``` p:"," _str:"x"=h\'_\' p:"," '
            '_str:"y"=H@"_"'
        ),
    ),
    (
        "T | where a == 'é' // é\n| take 1",
        (
            'id:"T" _p:"|" _id:"where" _id:"a" _p:"=" p:"=" _str:"\\u00e9"=\'_\' _p:"|" '
            '_id:"take" _num:"1"'
        ),
    ),
    (
        "T\u2028| take 1",
        (
            "error: The KQL contains a control or line-separator character (U+2028) at "
            "offset 1, so it cannot be analysed safely. The query was not sent."
        ),
    ),
]
