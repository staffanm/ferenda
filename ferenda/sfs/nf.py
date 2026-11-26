"""Project a Forfattning tree to the golden-corpus normal form.

Fragment ids replicate the reference projection's URI minting exactly, including
its quirks, since the golden corpus reflects them:

- ids are hierarchical prefix concatenations (B1 A2 U1 K3 P2 S1 N4 R5);
  avdelning/underavdelning prefixes are dropped whenever a kapitel prefix
  is present, and bilaga prefixes propagate into everything below.
- if a document has kapitel but fewer than two paragrafer numbered "1",
  paragraph numbering is continuous and the kapitel prefix is dropped
  from paragraf ids (P12 instead of K2P12).
- nodes without an ordinal of their own (rubrik, stycke, bilaga) are
  numbered by sibling position -- but position counting compares nodes by
  *content*, so a node whose content duplicates an earlier sibling gets
  the earlier node's number, which then collides...
- ...and a node whose fragment id collides with an already-minted one is
  suppressed: it and its entire subtree go id-less. The same applies to
  temporal variants (a kapitel/paragraf/rubrik/bilaga version not
  currently in force).

Övergångsbestämmelser are dropped from the structure section: the old
pipeline redistributes them into the amendment register, which the new
pipeline cannot build until the SFSR register data is parsed.

When a LagrumParser is supplied, every text node (stycke, listelement,
table cell, rubrik, upphävd placeholder) becomes a list of inline nodes:
plain `str` runs interleaved with `{"predicate", "uri", "text"}` link
objects, one per discovered reference, at its exact position in the text.
References resolve relative to the node's own fragment id (the nearest
identified ancestor's, for id-less nodes). This differs from the old
pipeline, which skipped headings/upphävd and emitted a separate flat
reference list instead of inlining.
"""

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ..lib import begrepp, lagrum, util
from ..lib.catalog import BASE
from ..lib.coe_ids import article_fragment
from ..lib.markdown import begrepp_uri
from . import bemyndigande, graphics, redaktionell
from . import register as register_mod
from .model import (
    Avdelning,
    Bilaga,
    Kapitel,
    Konventionsartikel,
    Konventionsavdelning,
    Konventionsbilaga,
    Konventionsinstrument,
    Konventionsstycke,
    Lista,
    Listelement,
    Listtext,
    Overgangsbestammelse,
    Overgangsbestammelser,
    Paragraf,
    Rubrik,
    Stycke,
    Tabell,
    Underavdelning,
    UpphavdParagraf,
    UpphavtKapitel,
)

# the scope phrases that open an SFS term-list paragraf ("I denna lag avses
# med ..."); all four detection modes apply to statute text
BEGREPP_RULES = begrepp.Rules(scopes=(
    "lagen", "förordningen", "balken", "denna lag", "denna förordning",
    "denna balk", "denna paragraf", "detta kapitel"))

# SFS statutes that incorporate an external treaty as a parallel-text appendix:
# an instrument's local fragment (`{sfs}#B1`, `{sfs}#B1P4`) → the `source/number`
# of the treaty it reproduces (eg. `coe/046`). The projection resolves this into
# the `{source}/{number}` URI so the incorporated articles become citable.
INCORPORATES = json.loads(
    (Path(__file__).parent / "data" / "incorporates.json")
    .read_text(encoding="utf-8"))


def incorporated_uri(basefile, fragment):
    """The URI of the treaty an incorporated instrument reproduces, or None."""
    spec = INCORPORATES.get("%s#%s" % (basefile, fragment))
    return "%s%s" % (BASE, spec) if spec else None


def to_normalform(doc, basefile, now=None, refparser=None,
                  suppress_temporal=True, register=None, sfst_header=None):
    proj = Projection(minter=IdMinter(continuous=is_continuous(doc),
                                      now=now or datetime.now(),
                                      suppress_temporal=suppress_temporal),
                      refparser=refparser,
                      basefile=basefile,
                      roadsigns=basefile in graphics.ROADSIGN_DOCS)
    structure = project_children(doc.children, (), proj, "")
    graphics.assign_gap_keys(structure)
    amendments = (build_amendments(doc, register, basefile, proj, refparser)
                  if register is not None else [])
    metadata = (register_mod.build_metadata(sfst_header, register, basefile)
                if register is not None and sfst_header is not None
                else {"uri": None, "properties": {}, "secondary": {}})
    uri = register_mod.amendment_uri(basefile, BASE)
    interlink_definitions(structure, uri.split("#", 1)[0])
    return {
        "uri": uri,
        "metadata": metadata,
        "structure": structure,
        "amendments": amendments,
        # which lag a förordning answers to, read from its ingress -- the
        # artifact is the source of truth for it, so the catalog stays a pure
        # consumer (see sfs.bemyndigande). Empty for a lag and for a förordning
        # that states neither formula.
        **bemyndigande.extract(structure, uri.split("#", 1)[0]),
    }


# the node types the term-use pass leaves alone: a heading is navigation, an
# upphavd placeholder is our own editorial note. Same exclusion the reference
# projection applies (`inline_references`)
NO_TERM_USES = frozenset({"rubrik", "upphavd"})


def _defined_terms(nodes, terms, frag=""):
    """{term: the fragment defining it} over a built structure, read off the
    ``dcterms:subject`` runs the definition pass already minted."""
    for node in nodes:
        eff = node.get("id") or frag
        for runs in _term_run_lists(node):
            for run in runs:
                if (isinstance(run, dict) and run.get("kind") == "term"
                        and run["predicate"] == "dcterms:subject"):
                    terms.setdefault(run["text"], eff)
        _defined_terms(node.get("children") or [], terms, eff)
    return terms


def _term_run_lists(node):
    """The inline-run lists a node holds: its own text, and a table row's
    cells."""
    if node["type"] in NO_TERM_USES:
        return []
    return ([node["text"]] if node.get("text") else []) + list(
        node.get("cells") or [])


def interlink_definitions(structure, doc_uri):
    """Link every later use of a term this act defines to the provision that
    defines it -- what eurlex has always done for EU acts, and what SFS did
    not: "uppgiftssamlingar" in 3 kap. 1 § lagen (2021:1172) about behandling
    av personuppgifter vid Försvarets radioanstalt was plain text, though
    1 kap. 5 § says what one is (Staffan, 2026-08-30).

    Measured over 400 random SFS artifacts: 6,786 links in 86 documents.
    Density stays under what the EU pages already carry -- NIS2 marks one term
    link per 40 words, skollagen (the sample's heaviest, 4,387 links off its 46
    defined terms) one per 133.

    Runs after the whole structure is built, because a term defined in the
    first chapter is used in the last. The definition's own span keeps the
    `dcterms:subject` link to the concept page it already had; a use is a
    `dcterms:references` link into this act, marked `kind="term"` so the
    renderer draws it with the hover preview (`lib.page`)."""
    terms = _defined_terms(structure, {})
    matcher, index = begrepp.build_matcher(terms, "swe")
    if not matcher:
        return

    def walk(nodes, frag=""):
        for node in nodes:
            eff = node.get("id") or frag
            if node["type"] not in NO_TERM_USES:
                if node.get("text"):
                    node["text"] = begrepp.mark_term_uses(
                        node["text"], matcher, index, doc_uri, eff)
                if node.get("cells"):
                    node["cells"] = [
                        begrepp.mark_term_uses(cell, matcher, index, doc_uri,
                                               eff)
                        for cell in node["cells"]]
            walk(node.get("children") or [], eff)

    walk(structure)


def inline_links(inline, source):
    """The (source, predicate, uri, context) tuples of the reference links in
    one inline-list text value. `context` is the *full text* of the node the
    links sit in -- not just each linked span -- so a diff shows the whole
    clause every reference was read from: the enumeration "… 3 kap. 1, 3, 4
    eller 10 § … yttrandefrihetsgrundlagen" is what makes a bare "10 §" resolve
    to that law's chapter 3, and judging the link needs that context."""
    context = "".join(r if isinstance(r, str) else r["text"] for r in inline)
    # a use of a term this act defines is not a citation: it carries
    # `dcterms:references` but the reference projection never emitted one, and
    # `lagen sfs validate` reported 1,322 of them as unexplained extras
    return [(source, run["predicate"], run["uri"], context)
            for run in inline
            if isinstance(run, dict) and run.get("kind") != "term"]


def inline_references(nodes, frag=""):
    """Reconstruct the flat (source-fragment, predicate, uri, text) reference
    tuples the reference projection emitted, from the links now inlined into the
    structure. Attribution mirrors the old scan exactly: every link in a
    stycke and its nested lists/tables is credited to the stycke's fragment;
    a top-level list's items to the enclosing structural fragment. Rubrik
    (headings), upphavd placeholders and top-level tables are excluded --
    the reference projection never scanned them (the new one does)."""
    refs = []
    for node in nodes:
        kind = node["type"]
        if kind in ("rubrik", "upphavd", "tabell"):
            continue
        eff = node.get("id") or frag
        # `redaktionell` is a retyped stycke and carries the same inline links
        # (a repeal notice links the repealing SFS); scanned as a container its
        # own runs would never be read and that link would be dropped
        if kind in ("stycke", "redaktionell"):
            refs += inline_links(node.get("text", []), eff)
            for child in node.get("children", []):
                if child["type"] == "punkt":
                    refs += inline_links(child.get("text", []), eff)
                elif child["type"] == "tabell":
                    for row in child["children"]:
                        for cell in row["cells"]:
                            refs += inline_links(cell, eff)
        elif kind == "lista":
            for item in node["children"]:
                refs += inline_links(item.get("text", []), frag)
        else:  # structural container: recurse, carrying its fragment down
            refs += inline_references(node.get("children", []), eff)
    return refs


def iter_overgangar(doc):
    """Every Overgangsbestammelse in document order. They sit inside
    Overgangsbestammelser containers, which the reference projection allowed at top
    level or (deliberate deviation) nested in a kapitel."""
    out = []
    def walk(nodes):
        for node in nodes:
            if isinstance(node, Overgangsbestammelse):
                out.append(node)  # its children are stycken, not more OBs
            else:
                walk(getattr(node, "children", []))
    walk(doc.children)
    return out


def build_amendments(doc, register, basefile, proj, refparser):
    """One amendment entry per register row (base act first, then every
    change act), keyed by URI, joined with the matching övergångsbestämmelse
    content. Omfattning tuples resolve against the base law via a fresh
    parser so the structure parser's learned law names don't leak in."""
    omfattning = lagrum.LagrumParser(refparser.namedlaws, basefile)
    forarbeten = lagrum.LagrumParser(refparser.namedlaws, basefile,
                                     parse_types=[lagrum.FORARBETEN])
    entries, order = {}, []
    for act in register.acts:
        uri = register_mod.amendment_uri(act.sfsnr, BASE)
        entries[uri] = {
            "uri": uri,
            "properties": register_mod.amendment_properties(
                act, basefile, omfattning, BASE),
            "forarbeten": register_mod.parse_forarbeten(
                act.rows.get("Förarbeten", ""), forarbeten)}
        order.append(uri)
    for ob in iter_overgangar(doc):
        uri = register_mod.amendment_uri(ob.sfsnr, BASE)
        if uri not in entries:
            entries[uri] = {"uri": uri, "properties": {}, "forarbeten": []}
            order.append(uri)
        entries[uri].setdefault("content", []).append(
            project_overgangsbestammelse(ob, proj))
    return [entries[uri] for uri in order]


def project_overgangsbestammelse(ob, proj):
    pairs = (("L", ":".join(register_mod.sfs_slug(ob.sfsnr))),)
    node_id = proj.minter.mint(pairs, ob)
    return {"type": "overgangsbestammelse", "id": node_id,
            "children": project_children(
                ob.children, pairs if node_id else None, proj, node_id or "",
                in_appendix=True)}


@dataclass
class Projection:
    minter: "IdMinter"
    refparser: lagrum.LagrumParser | None = None
    basefile: str | None = None
    roadsigns: bool = False
    _grafik: int = 0

    def grafik_id(self):
        """A fresh, collision-free id for one graphic gap (G1, G2, …). Grafik
        nodes are new -- not in the golden -- and identical markers (2002:780's
        five `/Formeln.../`) would dedup-collide under the content-keyed minter,
        so they get their own document-order sequence the .graphics layer binds
        to."""
        self._grafik += 1
        return "G%d" % self._grafik

    def inline(self, text, context, live=True, subject_terms=()):
        """Return `text` as a list of inline nodes: plain `str` runs and
        `{"predicate", "uri", "text"}` link objects, one per reference
        found, in document order. `context` is the node's own fragment,
        used for relative-reference resolution (the old _currenturl).
        Text without a refparser or a FILTER_LAW hit is a single run.

        `live` is False for content not in force at the projection date (a
        future/sunset temporal variant): such text carries no reference links.
        Its provision is id-suppressed, so any link would fall back to a bare
        ancestor fragment (a chapter), and it is not part of the consolidated
        citation graph anyway -- the reference projection omitted it too.

        An empty `context` marks an *unanchored* provision: one whose id the
        minter suppressed (content-equality dedup) with no id-bearing ancestor
        either, so a self-reference would attribute to an empty source. The old
        pipeline omitted those, so self-links are dropped here; references to
        other laws still link.

        `subject_terms` are the begreppsdefinition terms this node defines; each
        becomes a dcterms:subject link over its own span (kind "term"). One
        sentence can define several -- "... säkerhetskänslig verksamhet
        (verksamhetsutövare) ska utreda behovet av säkerhetsskydd
        (säkerhetsskyddsanalys)" defines both."""
        if not text:
            return []
        refs = []
        if live and self.refparser is not None and lagrum.FILTER_LAW.search(text):
            rp = self.refparser
            refs = rp.parse_text(text, context or None)
            if not context:
                selfuri = rp.self_law_uri
                refs = [r for r in refs
                        if r.uri != selfuri and not r.uri.startswith(selfuri + "#")]
        # the term-use links yield to any citation they overlap (a defined term
        # is often also a named-law/change-note reference on the same span), and
        # to each other -- interleave needs disjoint spans
        spans = []
        for subject_term in subject_terms:
            if (idx := text.find(subject_term)) >= 0:
                spans.append(lagrum.Ref(idx, idx + len(subject_term),
                                        subject_term, "dcterms:subject",
                                        begrepp_uri(subject_term),
                                        kind="term"))
        for span in spans:
            refs += lagrum.yield_overlaps([span], refs)
        if not refs:
            return [text]
        return lagrum.interleave(text, refs)


# containers the old _count_elements recursed into (those carrying a
# fragment_label); notably Overgangsbestammelser, listor and tabeller were
# invisible to the count
COUNTED = (Avdelning, Underavdelning, Kapitel, Paragraf, Stycke, Bilaga)


def is_continuous(doc):
    """Continuous § numbering: the document has kapitel, but at most one
    counted paragraf is numbered '1'."""
    kapitel = 0
    ettor = 0
    stack = [c for c in doc.children if isinstance(c, COUNTED)]
    while stack:
        node = stack.pop()
        if isinstance(node, Kapitel):
            kapitel += 1
        elif isinstance(node, Paragraf) and node.ordinal == "1":
            ettor += 1
        stack.extend(c for c in getattr(node, "children", [])
                     if isinstance(c, COUNTED))
    return kapitel > 0 and ettor < 2


def ordfrag(ordinal):
    return (ordinal or "").replace(" ", "")


def in_effect(node, now):
    """A temporal node variant is in force unless its dates say otherwise
    (string dates like 'den dag regeringen bestämmer' never disqualify)."""
    upphor = getattr(node, "upphor", None)
    ikrafttrader = getattr(node, "ikrafttrader", None)
    return ((isinstance(upphor, datetime) and now < upphor) or
            (isinstance(ikrafttrader, datetime) and now > ikrafttrader) or
            (isinstance(upphor, (type(None), str)) and
             isinstance(ikrafttrader, (type(None), str))))


TEMPORAL = (Kapitel, Paragraf, Rubrik, Bilaga)


def _in_force(node, minter):
    """Whether `node` is in force at the projection date -- the same test the
    minter uses to suppress its id. Not-in-force content keeps its place in the
    structure but emits no references (see Projection.inline)."""
    return not (minter.suppress_temporal and isinstance(node, TEMPORAL)
                and not in_effect(node, minter.now))


def temporal_dates(doc):
    """All upphor/ikrafttrader dates in the document -- the candidate
    moments where id suppression flips."""
    dates = set()
    stack = list(doc.children)
    while stack:
        node = stack.pop()
        for attr in ("upphor", "ikrafttrader"):
            value = getattr(node, attr, None)
            if isinstance(value, datetime):
                dates.add(value)
        stack.extend(getattr(node, "children", []))
    return sorted(dates)


class IdMinter:
    def __init__(self, continuous, now, suppress_temporal=True):
        self.continuous = continuous
        self.now = now
        self.suppress_temporal = suppress_temporal
        self.minted = set()

    def mint(self, pairs, node, in_force=None):
        """pairs is the ordered (letter, ordinal-fragment) prefix chain,
        or None if an ancestor was suppressed. Returns a fragment id or
        None (suppressed)."""
        if pairs is None:
            return None
        letters = [letter for letter, frag in pairs]
        skipped = []
        for letter, frag in pairs:
            if letter in ("A", "U") and "K" in letters:
                continue
            if letter == "K" and "P" in letters and self.continuous:
                continue
            skipped.append((letter, frag))
        fragment = "".join(letter + frag for letter, frag in skipped)
        if fragment in self.minted:
            return None
        effective = in_force if in_force is not None else in_effect(node, self.now)
        if (self.suppress_temporal and isinstance(node, TEMPORAL)
                and not effective):
            return None
        self.minted.add(fragment)
        return fragment


def content_key(node):
    """Equality key replicating the old element model exactly (verified
    against ferenda.sources.legal.se.elements): OrdinalElement types
    compare by ordinal ONLY (a list item's text is ignored!), str-based
    types by text, list-based types elementwise -- attributes like a
    bilaga's rubrik never participate."""
    match node:
        case Rubrik():
            return node.text
        case Stycke():
            return (node.text,) + tuple(content_key(c) for c in node.children)
        case Lista():
            return tuple(content_key(c) for c in node.children)
        case Listtext():
            return node.text
        case Listelement() | Paragraf() | Kapitel() | Avdelning() \
                | Underavdelning():
            return ("OE", node.ordinal)
        case Bilaga():
            return tuple(content_key(c) for c in node.children)
        case Konventionsbilaga():
            return tuple(content_key(c) for c in node.instruments)
        case Konventionsinstrument():
            return (node.protokoll, tuple(content_key(c) for c in node.children))
        case Konventionsavdelning() | Konventionsartikel():
            return (type(node).__name__, node.ordinal)
        case Konventionsstycke():
            return tuple(node.texter.items())
        case Tabell():
            return tuple(tuple(row.cells) for row in node.rows)
        case UpphavtKapitel() | UpphavdParagraf():
            return node.text
        case _:
            return id(node)


def position_ordinal(node, siblings):
    """Sibling position of `node`, where iteration stops at the first
    sibling whose content equals `node` (the old == semantics)."""
    key = content_key(node)
    pos = 0
    for sibling in siblings:
        if type(sibling) is type(node):
            pos += 1
        if content_key(sibling) == key:
            break
    return str(pos)


def extend(pairs, letter, frag):
    return None if pairs is None else pairs + ((letter, frag),)


def temporal_fields(node):
    """The upphor/ikrafttrader state of a temporal variant, JSON-ready for the
    NF node: a datetime becomes its ISO date, the source's verbatim
    authorization string ("den dag som regeringen bestämmer") passes through,
    unset fields are omitted. The consolidated source prints announced but not
    yet consolidated amendments as sibling variants; without these fields the
    reader cannot tell which variant is in force (and graphics cannot resolve
    a per-variant provenance)."""
    out = {}
    for attr in ("upphor", "ikrafttrader"):
        value = getattr(node, attr)   # every caller's type defines both fields
        if isinstance(value, datetime):
            out[attr] = value.date().isoformat()
        elif value:
            out[attr] = value
    return out


def grafik_node(proj, sort, satt_av, **extra):
    """A typed graphic-gap node: an omitted graphic/formula/table the published
    SFS carries. `satt_av` is the amending SFS whose PDF holds the in-force
    version (None -> the base act's own PDF)."""
    return {"type": "grafik", "id": proj.grafik_id(), "sort": sort,
            "satt_av": satt_av, **extra}


def retype_editorial(nf, stycke):
    """Retype a projected stycke as ``redaktionell`` when its whole text is a
    publisher's editorial note rather than statute text (`redaktionell.py`).

    Retypes the finished node instead of building a fresh one so the id, the
    inline runs and the paragraf beteckning are carried over untouched -- a
    repeal notice keeps its link to the repealing SFS, and any anchor already
    pointing at the stycke still resolves. Only `type` changes, plus the two
    fields that say which note it is."""
    ed = redaktionell.editorial(util.normalize_space(stycke.text))
    if not ed:
        return nf
    return {**nf, "type": "redaktionell", "sort": ed[0], "satt_av": ed[1]}


def project_children(children, pairs, proj, frag, live=True, satt_av=None,
                     in_appendix=False):
    gov = graphics.governing_sfs(children) or satt_av
    out = []
    for node in children:
        match node:
            case Avdelning():
                sub = extend(pairs, "A", ordfrag(node.ordinal))
                node_id = proj.minter.mint(sub, node)
                ctx = node_id or frag
                kids = [rubrik_nf(node.rubrik, 1, proj, ctx, live=live)]
                if node.underrubrik:
                    kids.append(rubrik_nf(node.underrubrik, 2, proj, ctx, live=live))
                kids += project_children(node.children, sub if node_id else None,
                                         proj, ctx, live, satt_av=gov,
                                         in_appendix=in_appendix)
                out.append({"type": "avdelning", "id": node_id,
                            "ordinal": node.ordinal, "children": kids})
            case Underavdelning():
                sub = extend(pairs, "U", ordfrag(node.ordinal))
                node_id = proj.minter.mint(sub, node)
                ctx = node_id or frag
                kids = [rubrik_nf(node.rubrik, 1, proj, ctx, live=live)]
                kids += project_children(node.children, sub if node_id else None,
                                         proj, ctx, live, satt_av=gov,
                                         in_appendix=in_appendix)
                out.append({"type": "underavdelning", "id": node_id,
                            "children": kids})
            case Kapitel():
                sub = extend(pairs, "K", ordfrag(node.ordinal))
                empty_variant = (not node.children and any(
                    isinstance(s, Kapitel) and s.ordinal == node.ordinal and s.children
                    for s in children))
                pred = next((s for s in children if isinstance(s, Kapitel)
                             and s.ordinal == node.ordinal and not s.children), None)
                is_in_force = _in_force(node, proj.minter) or (
                    pred is not None and _in_force(pred, proj.minter))
                node_id = None if empty_variant else proj.minter.mint(
                    sub, node, in_force=is_in_force)
                ctx = node_id or frag
                clive = live and is_in_force
                kids = [rubrik_nf(node.rubrik, 1, proj, ctx, live=clive)]
                kids += project_children(node.children, sub if node_id else None,
                                         proj, ctx, clive, satt_av=gov,
                                         in_appendix=in_appendix)
                out.append({"type": "kapitel", "id": node_id,
                            "ordinal": node.ordinal,
                            **temporal_fields(node), "children": kids})
            case UpphavtKapitel() | UpphavdParagraf():
                out.append({"type": "upphavd",
                            "text": proj.inline(
                                util.normalize_space(node.text), frag, live)})
            case Paragraf():
                sub = extend(pairs, "P", ordfrag(node.ordinal))
                node_id = proj.minter.mint(sub, node)
                plive = live and _in_force(node, proj.minter)
                out.append({"type": "paragraf", "id": node_id,
                            "ordinal": node.ordinal,
                            **temporal_fields(node),
                            "children": project_paragraf(
                                node, sub if node_id else None, proj,
                                node_id or frag, plive, satt_av=gov,
                                in_appendix=in_appendix)})
            case Rubrik():
                sub = extend(pairs, "R", position_ordinal(node, children))
                node_id = proj.minter.mint(sub, node)
                heading, sort = graphics.heading_gap(node.text or "")
                out.append({**rubrik_nf(heading,
                                        3 if node.underrubrik else 2,
                                        proj, node_id or frag, id=node_id,
                                        live=live and _in_force(node, proj.minter)),
                            **temporal_fields(node)})
                if sort:
                    out.append(grafik_node(
                        proj, sort, graphics.marker_provenance(node.text) or gov))
            case Stycke():
                gap = graphics.marker_gap(util.normalize_space(node.text))
                if gap:
                    out.append(grafik_node(proj, gap[0], gap[1] or gov))
                else:
                    sub = extend(pairs, "S", position_ordinal(node, children))
                    out.append(retype_editorial(
                        stycke_nf(node, sub, proj, frag, live, satt_av=gov,
                                  in_appendix=in_appendix),
                        node))
            case Lista():
                out.append({"type": "lista", "id": None,
                            "children": flatten_list(node, pairs, proj, frag, live)})
            case Tabell():
                out.append(tabell_nf(node, proj, frag, live, satt_av=gov))
            case Bilaga():
                sub = extend(pairs, "B", position_ordinal(node, children))
                node_id = proj.minter.mint(sub, node)
                ctx = node_id or frag
                blive = live and _in_force(node, proj.minter)
                heading, sort = graphics.heading_gap(node.rubrik)
                kids = [rubrik_nf(heading, 1, proj, ctx, live=blive)]
                # the whole appendix may be dropped, its marker left on the
                # heading ("Bilaga 1 /Bilagan är inte med här/") -- the same
                # split the Rubrik case makes, which a bilaga never reaches
                if sort:
                    kids.append(grafik_node(
                        proj, sort,
                        graphics.marker_provenance(node.rubrik) or gov))
                kids += project_children(node.children, sub if node_id else None,
                                         proj, ctx, blive, satt_av=gov,
                                         in_appendix=True)
                out.append({"type": "bilaga", "id": node_id,
                            **temporal_fields(node), "children": kids})
            case Konventionsbilaga():
                out.append(project_konventionsbilaga(node, frag, proj, live))
            case Overgangsbestammelser():
                pass  # redistributed into the amendment register downstream
    return out


def _language_version(language, text, proj, context, live, treaty=None):
    runs = ([{"predicate": "rdfs:seeAlso", "uri": treaty, "text": text}]
            if treaty else proj.inline(util.normalize_space(text), context, live))
    return {
        "language": language,
        "text": runs,
    }


def _parallel_paragraphs(paragraphs, proj, context, live, languages):
    return [
        {"type": "konventionsstycke", "id": None,
         "versions": [
             _language_version(language, paragraph.texter[language], proj,
                               context, live)
             for language in languages
         ]}
        for paragraph in paragraphs
    ]


def project_konventionsbilaga(node, frag, proj, live=True):
    """Project a multilingual convention corpus without flattening away its
    cross-language alignment. Every heading and aligned paragraph version still
    uses ordinary ``text`` runs, so shared link extraction remains generic. The
    language set and order come from the appendix itself (two or three)."""
    languages = node.languages
    instruments = []
    for instrument in node.instruments:
        # the base convention anchors at the bilaga fragment (#B1); each protocol
        # suffixes its number (#B1P4). The treaty it reproduces is resolved from
        # that fragment through incorporates.json.
        instrument_id = "%sP%s" % (frag, instrument.protokoll) \
            if instrument.protokoll else frag
        uri = incorporated_uri(proj.basefile, instrument_id)
        versions = [
            _language_version(
                language, instrument.rubriker[language],
                proj, instrument_id, live,
                treaty=uri)
            for language in languages
        ]
        children = []
        for child in instrument.children:
            if isinstance(child, Konventionsavdelning):
                child_id = "%sSec%s" % (instrument_id, child.ordinal)
                child_uri = "%s#Sec%s" % (uri, child.ordinal) if uri else None
                children.append({
                    "type": "konventionsavdelning",
                    "id": child_id,
                    "ordinal": child.ordinal,
                    "uri": child_uri,
                    "versions": [
                        _language_version(language, child.rubriker[language],
                                          proj, child_id, live, treaty=child_uri)
                        for language in languages
                    ],
                })
            else:
                assert isinstance(child, Konventionsartikel), \
                    "unknown convention appendix child %r" % child
                child_id = "%sA%s" % (instrument_id, ordfrag(child.ordinal))
                child_uri = "%s#%s" % (uri, article_fragment(child.ordinal)) \
                    if uri else None
                children.append({
                    "type": "konventionsartikel",
                    "id": child_id,
                    "ordinal": child.ordinal,
                    "uri": child_uri,
                    "versions": [
                        _language_version(
                            language, child.rubriker[language],
                            proj, child_id, live,
                            treaty=child_uri)
                        for language in languages
                    ],
                    "paragraphs": _parallel_paragraphs(
                        child.texter, proj, child_id, live, languages),
                })
        instruments.append({
            "type": "konventionsinstrument",
            "id": instrument_id,
            "protocol": instrument.protokoll,
            "uri": uri,
            "versions": versions,
            "paragraphs": _parallel_paragraphs(
                instrument.ingresser, proj, instrument_id, live, languages),
            "children": children,
        })
    return {
        "type": "konventionsbilaga",
        "id": None,
        "languages": list(languages),
        "children": instruments,
    }


def project_paragraf(paragraf, pairs, proj, frag, live=True, satt_av=None,
                     in_appendix=False):
    gov = graphics.governing_sfs(paragraf.children) or satt_av
    mode = BEGREPP_RULES.paragraf_mode([getattr(s, "text", "") or ""
                                  for s in paragraf.children], in_appendix)
    out = []
    for node in paragraf.children:
        gap = graphics.marker_gap(util.normalize_space(node.text))
        if gap:
            out.append(grafik_node(proj, gap[0], gap[1] or gov))
            continue
        sub = extend(pairs, "S", position_ordinal(node, paragraf.children))
        nf = stycke_nf(node, sub, proj, frag, live, mode=mode, satt_av=gov,
                       in_appendix=in_appendix)
        if node is paragraf.children[0]:
            nf["beteckning"] = beteckning(paragraf)
        out.append(retype_editorial(nf, node))
    return out


def beteckning(paragraf):
    b = paragraf.ordinal + " \xa7"
    if paragraf.moment:
        b += " " + paragraf.moment + " mom."
    return b


def stycke_nf(stycke, pairs, proj, frag, live=True, mode=None, satt_av=None,
              in_appendix=False):
    node_id = proj.minter.mint(pairs, stycke)
    eff = node_id or frag
    text = util.normalize_space(stycke.text)
    terms = (BEGREPP_RULES.defined_terms(text, mode, "stycke", in_appendix)
             if mode else [])
    nf = {"type": "stycke", "id": node_id,
          "text": proj.inline(text, eff, live, subject_terms=terms)}
    # the old find_definitions stops recursing once a term is found in a subtree
    submode = None if terms else mode
    items = []
    for child in stycke.children:
        if isinstance(child, Lista):
            items.extend(flatten_list(child, pairs if node_id else None,
                                      proj, eff, live, mode=submode))
        elif isinstance(child, Tabell):
            items.append(tabell_nf(child, proj, eff, live, mode=submode,
                                   satt_av=satt_av,
                                   pairs=pairs if node_id else None))
    if items:
        nf["children"] = items
    return nf


def flatten_list(lista, pairs, proj, frag, live=True, mode=None):
    """Golden normal form flattens nested lists into document order.
    References in each item resolve against the item's own id."""
    out = []
    for item in lista.children:
        if isinstance(item, Listtext):
            # words in the list that are no item carry no id of their own;
            # `of` names the node the list sits in (its item, or its stycke),
            # so the renderer sets them there, in document order among the
            # items
            out.append({"type": "listtext", "id": None, "of": frag or None,
                        "text": proj.inline(util.normalize_space(item.text),
                                            frag, live)})
            continue
        sub = extend(pairs, "N", ordfrag(item.ordinal))
        item_id = proj.minter.mint(sub, item)
        eff = item_id or frag
        text = util.normalize_space(item.text)
        terms = BEGREPP_RULES.defined_terms(text, mode, "listelement") if mode else []
        # an entry of a list without markers is counted for its id, but the
        # page shows no marker the source does not print. `kind` preserves the
        # source list kind ("numrerad", "bokstav", "romersk", "versal",
        # "strecksats", "omarkerad") so renderers and API readers can tell a
        # dash item's positional ordinal from a statute's own numbering (#116).
        out.append({"type": "punkt", "id": item_id, "kind": lista.kind,
                    "ordinal": None if lista.kind == "omarkerad" else item.ordinal,
                    "text": proj.inline(text, eff, live, subject_terms=terms)})
        submode = None if terms else mode
        for sublist in item.children:
            out.extend(flatten_list(sublist, sub if item_id else None,
                                    proj, eff, live, mode=submode))
    return out


def tabell_nf(tabell, proj, context, live=True, mode=None, satt_av=None,
              pairs=None):
    """`pairs` is the enclosing stycke's id chain, and only a row that *defines
    a term* mints an id from it ("K1P5S1T3", the T for tabellrad).

    An SFS act sets its term list as a table under one announcing sentence, so
    without a row anchor every definition in it shares the stycke's id and a
    link to a defined term lands on "I denna lag används följande ord och
    uttryck" -- which says nothing about the term (Staffan, 2026-08-30). An
    ordinary table row stays anchorless: an id exists where something
    addressable lives, and minting one per row of every SFS table would restate
    the whole golden corpus to no reader's benefit."""
    rows = []
    for n, row in enumerate(tabell.rows, 1):
        # only the first cell of a row can name a term
        terms = (BEGREPP_RULES.defined_terms(util.normalize_space(row.cells[0]),
                                       mode, "tabellrad")
                 if mode and row.cells else [])
        row_id = (proj.minter.mint(extend(pairs, "T", str(n)), row)
                  if terms and pairs is not None else None)
        cells = [proj.inline(util.normalize_space(cell), row_id or context,
                             live, subject_terms=(terms if i == 0 else []))
                 for i, cell in enumerate(row.cells)]
        rad = {"type": "rad", "cells": cells, **temporal_fields(row)}
        if row_id:
            rad["id"] = row_id
        # a road-sign designator cell (2007:90) is the trace of a dropped sign
        # image; no marker exists, so the code itself flags the gap
        code = (graphics.roadsign_code(util.normalize_space(row.cells[0]))
                if proj.roadsigns and row.cells else None)
        if code:
            rad["grafik"] = grafik_node(proj, "vagmarke", satt_av, code=code)
        rows.append(rad)
    return {"type": "tabell", "id": None, "children": rows}


def rubrik_nf(text, level, proj, context, id=None, live=True):
    return {"type": "rubrik", "id": id, "level": level,
            "text": proj.inline(util.normalize_space(text or ""), context, live)}
