"""Short notices must retain the prose after their decision date."""

from pathlib import Path

from ferenda.foreskrift import parse as fp
from ferenda.foreskrift.model import Block
from ferenda.lib.lagrum import sfs_parser
from ferenda.lib.text import node_text


def test_decision_date_only_ends_the_masthead_when_no_prose_follows():
    for ending in (".", ";", ""):
        blocks = [Block("stycke", "beslutade den 22 februari 2010" + ending, 1),
                  Block("stycke", "Dessa föreskrifter gäller ordningsbot.", 1)]
        assert fp._body_start(blocks) == (1, True)
    blocks = [Block("stycke", "Riksåklagaren beslutade den 22 februari 2010 "
                    "om ändring i föreskrifterna.", 1)]
    assert fp._body_start(blocks) == (0, True)
    assert fp._ingress_start(blocks, 0) == 0


def test_a_publication_date_after_the_decision_date_stays_in_the_masthead():
    # PDF extraction can append the publication-date column after the
    # decision date. Its month name is not substantive notice text.
    blocks = [Block("stycke", "Utkom från trycket beslutade den 31 januari 2022. "
                    "den 4 februari 2022", 1),
              Block("stycke", "Dessa föreskrifter gäller ordningsbot.", 1)]
    assert fp._body_start(blocks) == (1, True)


def test_aafs_2010_1_retains_the_notice_body():
    # Official PDF downloaded 2026-10-17:
    # https://www.aklagare.se/globalassets/dokument/
    # afs-forfattningssamling-alla-utom-konsoliderade/afs-2010-01.pdf
    # Both body sentences reflow into one block. Dropping the whole decision
    # block used to publish an empty structure, despite the PDF having text.
    pdf = Path(__file__).parent / "files/foreskrift/aafs-2010-1.pdf"
    body, metadata, notes = fp.parse_pdf(
        pdf, "ÅFS 2010:1", sfs_parser("foreskrift", fp.PARSE_TYPES), fs="aafs")
    assert len(body) == 1
    assert body[0]["type"] == "stycke"
    assert node_text(body[0]) == (
        "Riksåklagaren beslutade den 22 februari 2010 om ändring i Riksåklagarens "
        "föreskrifter (1999:178) om ordningsbot för vissa brott. Författningen som "
        "träder i kraft den 31 mars 2010 har kungjorts i Svensk Författningssamling "
        "(2010:114).")
    assert metadata["beslutsdatum"] == "2010-02-22"
    assert metadata["ikrafttradandedatum"] == "2010-03-31"
    assert notes == []


def test_a_decision_date_in_the_first_provision_does_not_hide_the_ingress():
    blocks = [Block("rubrik", "Myndighetens föreskrifter om stöd;", 1),
              Block("stycke", "Myndigheten föreskriver följande med stöd av lagen.", 1),
              Block("paragraf", "1 § De föreskrifter myndigheten beslutade den "
                    "22 februari 2010 ska tillämpas.", 1, num="1")]
    assert fp._body_start(blocks) == (2, True)
    assert fp._ingress_start(blocks, 2) == 1


def _split(text, *after):
    """The masthead's and the body's texts of a notice whose last masthead line
    the reflow joined to `text`."""
    blocks = fp._split_masthead([Block("stycke", text, 1),
                                 *(Block("stycke", t, 1) for t in after)])
    start, separated = fp._body_start(blocks)
    assert separated
    return [b.text for b in blocks[:start]], [b.text for b in blocks[start:]]


def test_a_masthead_line_joined_to_the_notice_is_cut_after_the_date():
    # SCBFS 2017:7: a new sentence opens right after the decision date
    assert _split("beslutat den 11 april 2017 Statistiska centralbyrån ger till känna "
                  "att konsumentprisindex fastställs till 319,68.") == (
        ["beslutat den 11 april 2017"],
        ["Statistiska centralbyrån ger till känna att konsumentprisindex fastställs till 319,68."])


def test_the_publication_stamp_beside_the_decision_date_stays_in_the_masthead():
    body = "Med stöd av 2 § förordningen (1999:729) fastställer Kammarkollegiet avgiften."
    for stamp in ("beslutade den 27 november 2002. Utkom från trycket den 16 januari 2003",
                  "Utkom från trycket den 7 beslutade den 13 augusti 2001. september 2001"):
        # KAMFS 2002:2 and 2001:2, whose column break cuts the stamp's date
        assert _split(stamp + " " + body) == ([stamp], [body])
    # RPSFS 2013:10: the stamp ends the block, and the notice is the next one
    stamp = "beslutade den 28 juni 2013. Utkom från trycket den 10 juli 2013"
    assert _split(stamp, body) == ([stamp], [body])


def test_a_notice_joined_to_its_whole_masthead_keeps_its_text():
    # SKOLFS 1996:14. The sentence names the författningssamling, which is
    # masthead furniture elsewhere, and nothing follows it.
    masthead = ("Utkom från trycket den 4 september 1996 Förordning om skolindex "
                "för år 1997 1996-06-19")
    body = ("Regeringen föreskriver att som sådant skolindex skall tillämpas indextalet "
            "1,0238. Denna förordning skall kungöras i Statens skolverks författningssamling.")
    assert _split(masthead + " " + body) == ([masthead], [body])
    blocks = fp._split_masthead([Block("stycke", masthead + " " + body, 1)])
    start, _ = fp._body_start(blocks)
    assert fp._ingress_start(blocks, start) == start
    # the title is still read up to the verb that closes the masthead
    titled = fp._masthead_blocks(blocks, start)
    assert fp.title_from_masthead(titled, len(titled)) == "Förordning om skolindex för år 1997"


def test_a_document_with_provisions_is_not_cut():
    blocks = [Block("stycke", "beslutade den 1 mars 2020. Myndigheten ger råd.", 1),
              Block("paragraf", "1 § Text.", 1, num="1")]
    assert fp._split_masthead(blocks) == blocks
