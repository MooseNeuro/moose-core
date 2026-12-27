# writer.py --- clean-room SBML writer for MOOSE
#
"""
Writes a MOOSE reaction-diffusion model (compartments, Pool/BufPool,
Reac, MMenz, Enz, Function-driven rules, diffusion constants) out as
standard SBML.

Unit convention (mirrors units.py exactly, in the inverse direction)
----------------------------------------------------------------------
* substance = mole (SBML default -- no UnitDefinition needed: an absent
  'substance' UnitDefinition means substance_scale()==1 on read).
* volume = a UnitDefinition ('m3') of one cubic metre, set as the model's
  default volumeUnits, so a compartment's size is written verbatim as its
  MOOSE volume (already SI m^3) and size_scale() comes back 1.0 on read.
* every species is hasOnlySubstanceUnits="true": its value in a kinetic
  law or rule is its amount in mole, so initialAmount = nInit/NA exactly
  inverts species_ninit(), and no per-reaction compartment-size factor is
  needed in a kinetic law formula.

Reaction rate constants
----------------------------------------------------------------------
MOOSE's Reac.numKf/numKb (Enz.k1/k2/k3) are volume-independent rate
constants defined on molecule *counts* n = amount*NA (see Reac.cpp /
convertConcToNumRateUsingMesh -- this is true whether or not the reaction
is single- or cross-compartment, and needs no solver to be built). Writing
a kinetic law in terms of species *amount* a (mole) instead of n means
every rate constant of a monomial of total order k (number of reactant
instances feeding that monomial, counting stoichiometry) picks up a factor
NA**(k-1):

    dn/dt = numK * prod(n_i^st_i) = numK * NA**k * prod(a_i^st_i)
    da/dt = dn/dt / NA            = numK * NA**(k-1) * prod(a_i^st_i)

so Kf_val = numKf * NA**(order_sub-1) is exactly the coefficient the SBML
kinetic law (written against amounts) must use, and symmetrically for
Kb_val/order_prd. The same relation, with order=1, leaves an intensive rate
constant (Enz.k3/kcat) unchanged -- so one formula covers both cases.

MMenz.kcat/Km are already in the mixed convention rate = kcat*E*S/(Km+S)
with E, S as *concentrations*; substituting conc = amount/volume gives
rate [mol/s] = kcat * E_a * S_a / (Km*V + S_a), i.e. kcat is unchanged and
Km_val = Km * V (V = the enzyme's own compartment volume, in m^3). For
several distinct substrates, or one substrate wired with stoichiometry > 1,
S is the *product* of every wired substrate value (repeats included) in
both the numerator and denominator with Km unscaled.

Limitations
----------------------------------------------------------------------
* A Function feeding a pool via 'increment'/'setN' is converted to a
  MathML rule by literal token substitution (x0, x1, ... -> the connected
  pool's amount*NA, matching the 'nOut'/x[i] push convention reader.py's
  _Inputs uses -- see its docstring for why that convention, and not a
  'requestOut' pull, is the one Stoich's compiler actually recognizes)
  through libsbml's infix-formula parser; a Function using constructs the
  parser can't express (piecewise/logical operators) is reported
  unsupported and no rule is written.
* A pool that is both a reaction participant *and* Function-driven (a
  partial-ODE assembly, mixing native kinetics with a Function remainder)
  cannot be represented as a single SBML rate law; the reaction side is
  written and the Function contribution is reported unsupported.
* SBML-spatial geometry is not written (nothing to write: the reader does
  not build one either); only diffusion coefficients are round-tripped.
"""

import re
from xml.sax.saxutils import escape as _xml_escape

import libsbml
import moose
from moose import _moose
from moose.chemUtil.chemConnectUtil import findCompartment
from moose.fixXreacs import restoreXreacs

from .report import WriteReport
from .units import AVOGADRO

_ID_RE = re.compile(r'[^A-Za-z0-9_]')
_TOKEN_RE = re.compile(r'\bx(\d+)\b')
_TIME_RE = re.compile(r'\bt\b')

# ----------------------------------------------------------------------
# GUI layout (position/size/color) round-trip
# ----------------------------------------------------------------------
# Every compartment/species/reaction/group/rule-target optionally carries
# a moose.Annotator child ("<path>/info") holding x/y/color/textColor/
# width/height -- purely GUI metadata with no bearing on simulation, but
# worth round-tripping faithfully so a model saved from a GUI and
# reloaded still looks the way it was left. Written as standard SBML
# Layout (position/size, via a glyph per object) + Render (fill/stroke
# color, via a Style keyed to that glyph's id) -- the canonical
# mechanism for this, readable by any Layout/Render-aware tool (COPASI
# is a reference implementation of both), not just moose -- rather than
# the old custom moose:xCord/yCord/bgColor/... annotation fields this
# replaces. reader.py still falls back to reading that old shape for a
# file saved before this migration.
_MOOSE_NS = 'http://www.moose.ncbs.res.in'
_LAYOUT_NS = 'http://www.sbml.org/sbml/level3/version1/layout/version1'
_RENDER_NS = 'http://www.sbml.org/sbml/level3/version1/render/version1'


def _wrap_notes_xhtml(text):
    """Plain text -> a valid SBML <notes> element (an XHTML fragment, as
    the spec requires). Every SBase (species/reaction/compartment/...) has
    its own native notes child -- this is the canonical place for
    free-text notes, not a custom annotation field, so a file this writes
    is directly readable by any SBML-aware tool, not just moose."""
    escaped = _xml_escape(text).replace('\n', '<br/>')
    return f'<notes><body xmlns="http://www.w3.org/1999/xhtml"><p>{escaped}</p></body></notes>'


def _any_colored_or_flipped(root):
    """True if ANY object anywhere under root has a GUI color, flip, or
    parentSide state set -- used once, up front, to decide whether the
    'render' package needs registering at all (same gating pattern as
    'spatial'/'groups' already use for their own conditional needs)."""
    for elem in _moose.wildcardFind(root.path + '/##'):
        info_path = moose.element(elem).path + '/info'
        if _moose.exists(info_path):
            info = moose.element(info_path)
            if info.color or info.textColor or info.flipped or info.parentSide:
                return True
    return False


def _create_glyph(mdl, sbml_obj):
    """A Layout-package glyph representing sbml_obj -- the specific glyph
    type mirrors sbml_obj's own SBML type (compartment/species/reaction),
    since each of those has a dedicated glyph class with its own id-typed
    reference attribute; anything else (a Group, or a Rule representing a
    Function-driven pool/enzyme) uses a GeneralGlyph instead, referenced
    by id if sbml_obj has one (Group) or by metaid if not (Rule -- SBML
    Core gives Rule no id attribute at all, only metaid, so one is
    manufactured here the first time it's needed)."""
    typecode = sbml_obj.getTypeCode()
    glyph_id = mdl.ids.make('glyph_' + (sbml_obj.getId() if sbml_obj.isSetId() else 'rule'))
    if typecode == libsbml.SBML_COMPARTMENT:
        g = mdl.layout.createCompartmentGlyph()
        g.setCompartmentId(sbml_obj.getId())
    elif typecode == libsbml.SBML_SPECIES:
        g = mdl.layout.createSpeciesGlyph()
        g.setSpeciesId(sbml_obj.getId())
        mdl.species_glyph_id[sbml_obj.getId()] = glyph_id
    elif typecode == libsbml.SBML_REACTION:
        g = mdl.layout.createReactionGlyph()
        g.setReactionId(sbml_obj.getId())
        if _add_species_reference_glyphs(g, sbml_obj, mdl) == 0:
            # A <reactionGlyph> needs at least one real
            # speciesReferenceGlyph to be valid (verified directly) --
            # only possible here if every one of this reaction's own
            # participants happens to lack its own Annotator (species
            # normally always have one in real kkit-web models), so drop
            # the just-created, now-invalid glyph rather than write a
            # file that fails strict SBML validation.
            idx = mdl.layout.getNumReactionGlyphs() - 1
            mdl.layout.getListOfReactionGlyphs().remove(idx)
            return None
    else:
        g = mdl.layout.createGeneralGlyph()
        if sbml_obj.isSetId():
            g.setReferenceId(sbml_obj.getId())
        else:
            if not sbml_obj.isSetMetaId():
                sbml_obj.setMetaId(mdl.ids.make('meta_rule'))
            g.setMetaIdRef(sbml_obj.getMetaId())
    g.setId(glyph_id)
    return g


def _add_species_reference_glyphs(glyph, reaction, mdl):
    """A <reactionGlyph> is only valid with a (possibly single-element)
    listOfSpeciesReferenceGlyphs present (verified directly via
    checkConsistency() -- a bare boundingBox alone is accepted by a plain
    parse but rejected by full validation), one per participant, each
    naming its own SpeciesGlyph (not the species itself) and a role.
    Returns how many were actually added: normally every participant (a
    species always has its own SpeciesGlyph here, written before any
    reaction) but possibly zero, if every one of them happens to lack its
    own Annotator (no real kkit-web model does that, but a model built
    directly in Python without ever touching the GUI could) -- the caller
    (_create_glyph) handles that degenerate case."""
    roles = (
        (reaction.getListOfReactants(), libsbml.SPECIES_ROLE_SUBSTRATE),
        (reaction.getListOfProducts(), libsbml.SPECIES_ROLE_PRODUCT),
        (reaction.getListOfModifiers(), libsbml.SPECIES_ROLE_MODIFIER),
    )
    added = 0
    for refs, role in roles:
        for i in range(refs.size()):
            ref = refs.get(i)
            glyph_id = mdl.species_glyph_id.get(ref.getSpecies())
            if glyph_id is None:
                continue
            srg = glyph.createSpeciesReferenceGlyph()
            srg.setId(mdl.ids.make('srg'))
            srg.setSpeciesGlyphId(glyph_id)
            srg.setRole(role)
            added += 1
    return added


def _write_style(mdl, glyph_id, bg_color, text_color, flipped, parent_side):
    """fill = bgColor, stroke = textColor, name = a small 'flip=.../
    side=...' state tag, all on one RenderGroup Style keyed to glyph_id --
    one shared LocalRenderInformation block per model (made lazily, on
    the first object that actually needs one), since nearly every real
    kkit-web model either needs no styles at all or many, never just one.

    The tag is a plain Style.setName() string rather than RenderGroup's
    own 'transform' attribute (the textbook SBML-spec place for an
    orientation flip, a 2D affine matrix) because that attribute is
    broken in this libsbml build: the value reads back correctly
    in-memory but serializes to XML as "nan,nan,..." (confirmed
    directly). setName() is a plain SBase string attribute with no such
    issue."""
    if mdl.render_info is None:
        rplug = mdl.layout.getPlugin('render')
        mdl.render_info = rplug.createLocalRenderInformation()
        mdl.render_info.setId(mdl.ids.make('renderInfo'))
    style = mdl.render_info.createLocalStyle()
    style.setId(mdl.ids.make('style_' + glyph_id))
    style.addId(glyph_id)
    if flipped or parent_side:
        tag = f'flip={int(bool(flipped))}'
        if parent_side:
            tag += f';side={parent_side}'
        style.setName(tag)
    group = style.createGroup()
    if bg_color:
        group.setFill(bg_color)
    if text_color:
        group.setStroke(text_color)


def _write_glyph_and_style(sbml_obj, moose_path, mdl):
    info_path = moose_path + '/info'
    if not _moose.exists(info_path):
        return
    info = moose.element(info_path)
    if info.notes:
        sbml_obj.setNotes(_wrap_notes_xhtml(info.notes))
    glyph = _create_glyph(mdl, sbml_obj)
    if glyph is None:
        return
    # 0 here (never explicitly set, e.g. true of every species/reaction
    # glyph in current practice -- only compartments/groups get a real
    # size from kkit-web) is spec-valid (verified directly) and, unlike
    # some arbitrary nonzero default, preserves the old custom
    # annotation's own "no width/height field at all means unset" signal
    # faithfully -- kkit-web's own effectiveContainerBox relies on
    # `width > 0 || height > 0` specifically to mean "has a real stored
    # size" vs. "auto-fit around children," so a fake nonzero default
    # here would silently break that distinction for every compartment/
    # group that never had an explicit size.
    glyph.setBoundingBox(libsbml.BoundingBox(
        mdl.layout_ns, glyph.getId() + '_bb', info.x, info.y, info.width, info.height))
    if info.color or info.textColor or info.flipped or info.parentSide:
        _write_style(mdl, glyph.getId(), info.color, info.textColor, info.flipped, info.parentSide)


def _write_extra_annotation(sbml_obj, extra_fields):
    """Structural, reader-required markers with no canonical SBML home
    (enzComplex/enzPair/enzyme/cplx/pairReaction -- see _create_enz's own
    comment on why the reader needs these to reassemble an Enz pair) --
    NOT GUI metadata, so unrelated to the Layout/Render migration above;
    still the old custom moose:ModelAnnotation shape, same as before."""
    if not extra_fields:
        return
    body = ''.join(f'<moose:{name}>{value}</moose:{name}>' for name, value in extra_fields)
    sbml_obj.appendAnnotation(f'<moose:ModelAnnotation>{body}</moose:ModelAnnotation>')


class UnsupportedModel(Exception):
    """The model has nothing writable (e.g. no compartments)."""


class _Ids:
    """Hands out unique, SBML-legal SIds, mirroring reader ids where they
    started legal (mostly) so a round trip keeps recognizable names."""

    def __init__(self):
        self._used = set()

    def make(self, name):
        base = _ID_RE.sub('_', str(name)) or 'id'
        if base[0].isdigit():
            base = '_' + base
        sid, n = base, 2
        while sid in self._used:
            sid = f'{base}_{n}'
            n += 1
        self._used.add(sid)
        return sid


class _Model:
    """Bookkeeping shared across the write passes."""

    def __init__(self, sbml_model, report, layout, layout_ns):
        self.sbml = sbml_model
        self.report = report
        self.ids = _Ids()
        self.compartment_id = {}   # moose ChemCompt path -> SBML compartment id
        self.species_id = {}       # moose Pool/BufPool path -> SBML species id
        self.reaction_id = {}      # moose Reac/MMenz/Enz path -> SBML reaction id (Enz: list of 1-2)
        self.layout = layout
        self.layout_ns = layout_ns
        self.render_info = None    # lazily-created shared LocalRenderInformation
        self.species_glyph_id = {}  # SBML species id -> its own SpeciesGlyph id


# ----------------------------------------------------------------------
# compartments / species
# ----------------------------------------------------------------------
def _create_compartments(root, mdl):
    compts = _moose.wildcardFind(root.path + '/##[0][ISA=ChemCompt]')
    if not compts:
        raise UnsupportedModel(f'model {root.path!r} has no compartment (ChemCompt)')
    for c in compts:
        c = moose.element(c)
        sid = mdl.ids.make(c.name)
        sc = mdl.sbml.createCompartment()
        sc.setId(sid)
        sc.setName(c.name)
        sc.setSpatialDimensions(3)
        sc.setSize(c.volume)
        sc.setConstant(True)
        _write_glyph_and_style(sc, c.path, mdl)
        mdl.compartment_id[c.path] = sid
        mdl.report.compartments += 1


def _create_species(root, mdl):
    pools = _moose.wildcardFind(root.path + '/##[0][ISA=PoolBase]')
    for p in pools:
        p = moose.element(p)
        comp = findCompartment(p)
        if comp.path not in mdl.compartment_id:
            mdl.report.unsupported_add(
                f'species {p.path!r} has no enclosing compartment; skipped')
            continue
        sid = mdl.ids.make(p.name)
        sp = mdl.sbml.createSpecies()
        sp.setId(sid)
        sp.setName(p.name)
        sp.setCompartment(mdl.compartment_id[comp.path])
        sp.setHasOnlySubstanceUnits(True)
        sp.setInitialAmount(p.nInit / AVOGADRO)
        buffered = bool(p.isA['BufPool'])
        sp.setBoundaryCondition(buffered)
        sp.setConstant(buffered)
        # An Enz's own cplx pool is structurally nested directly under it
        # (kkit-web's moose_graph.is_enz_complex relies on exactly this
        # nesting to hide it from the GUI) -- SBML has no such nesting, so
        # mark it explicitly here for the reader to recreate the same
        # "don't display this" signal some other way.
        is_cplx = p.parent is not None and 'Enz' in p.parent.className
        _write_glyph_and_style(sp, p.path, mdl)
        if is_cplx:
            _write_extra_annotation(sp, [('enzComplex', '1')])
        mdl.species_id[p.path] = sid
        mdl.report.species += 1


# ----------------------------------------------------------------------
# diffusion (SBML L3 spatial DiffusionCoefficient)
# ----------------------------------------------------------------------
_SPATIAL_NS = 'http://www.sbml.org/sbml/level3/version1/spatial/version1'


def _any_diffusive(root):
    for p in _moose.wildcardFind(root.path + '/##[0][ISA=PoolBase]'):
        if moose.element(p).diffConst > 0:
            return True
    return False


def _mark_reactions_local(mdl):
    """Every Reaction gets a SpatialReactionPlugin once the spatial package
    is registered on the document, and SBML-spatial requires 'isLocal' be
    set on it; we do not model per-voxel-local vs bulk reactions, so mark
    every reaction local (a valid, harmless default the reader ignores)."""
    for i in range(mdl.sbml.getNumReactions()):
        reaction = mdl.sbml.getReaction(i)
        plug = reaction.getPlugin('spatial')
        if plug is not None:
            plug.setIsLocal(True)


def _write_diffusion(root, mdl):
    pools = _moose.wildcardFind(root.path + '/##[0][ISA=PoolBase]')
    for p in pools:
        p = moose.element(p)
        if p.diffConst <= 0 or p.path not in mdl.species_id:
            continue
        sid = mdl.species_id[p.path]
        prm = mdl.sbml.createParameter()
        prm.setId(mdl.ids.make(sid + '_diffConst'))
        prm.setValue(p.diffConst)
        prm.setConstant(True)
        plug = prm.getPlugin('spatial')
        if plug is None:
            mdl.report.warnings.append(
                'spatial package unavailable in this libsbml build; '
                f'diffConst for {p.path!r} not written')
            continue
        dc = plug.createDiffusionCoefficient()
        dc.setVariable(sid)
        dc.setType(libsbml.SPATIAL_DIFFUSIONKIND_ISOTROPIC)
        mdl.report.diffusing_species += 1


# ----------------------------------------------------------------------
# kinetics helpers
# ----------------------------------------------------------------------
def _counts(neighbors):
    """(ordered distinct elements, stoichiometry) for a neighbor list that
    may repeat an element once per unit of stoichiometry (see reader._wire)."""
    order, count = [], {}
    for n in neighbors:
        n = moose.element(n)
        if n.path not in count:
            order.append(n)
            count[n.path] = 0
        count[n.path] += 1
    return order, count


def _monomial(order, count, sid_of):
    if not order:
        return None
    parts = []
    for elem in order:
        st = count[elem.path]
        sid = sid_of[elem.path]
        parts.append(sid if st == 1 else f'{sid}^{st}')
    return '*'.join(parts)


def _species_reference(reaction, order, count, sid_of, kind):
    for elem in order:
        ref = reaction.createReactant() if kind == 'sub' else reaction.createProduct()
        ref.setSpecies(sid_of[elem.path])
        ref.setStoichiometry(count[elem.path])
        ref.setConstant(True)


def _set_kinetic_law(reaction, formula, params, mdl):
    kl = reaction.createKineticLaw()
    math = libsbml.parseL3Formula(formula)
    if math is None:
        mdl.report.unsupported_add(
            f'reaction {reaction.getId()!r}: could not parse generated formula {formula!r}')
        return False
    kl.setMath(math)
    for pid, value in params:
        lp = kl.createLocalParameter()
        lp.setId(pid)
        lp.setValue(value)
    return True


# ----------------------------------------------------------------------
# Reac -> mass-action SBML reaction
# ----------------------------------------------------------------------
def _create_reactions(root, mdl):
    for r in _moose.wildcardFind(root.path + '/##[0][ISA=Reac]'):
        r = moose.element(r)
        sub_order, sub_count = _counts(r.neighbors['sub'])
        prd_order, prd_count = _counts(r.neighbors['prd'])
        if not sub_order and not prd_order:
            mdl.report.unsupported_add(
                f'reaction {r.path!r} has neither substrate nor product; skipped')
            continue
        for elem in sub_order + prd_order:
            if elem.path not in mdl.species_id:
                mdl.report.unsupported_add(
                    f'reaction {r.path!r} references unwritten species {elem.path!r}; skipped')
                break
        else:
            _emit_reac(r, sub_order, sub_count, prd_order, prd_count, mdl)


def _emit_reac(r, sub_order, sub_count, prd_order, prd_count, mdl):
    order_sub = sum(sub_count.values())
    order_prd = sum(prd_count.values())
    reaction = mdl.sbml.createReaction()
    rid = mdl.ids.make(r.name)
    reaction.setId(rid)
    reaction.setName(r.name)
    reaction.setFast(False)

    _species_reference(reaction, sub_order, sub_count, mdl.species_id, 'sub')
    _species_reference(reaction, prd_order, prd_count, mdl.species_id, 'prd')

    fwd = _monomial(sub_order, sub_count, mdl.species_id)
    bwd = _monomial(prd_order, prd_count, mdl.species_id) if prd_order else None

    params = [('kf', r.numKf * AVOGADRO ** (order_sub - 1))]
    formula = 'kf' if fwd is None else f'kf*{fwd}'
    reversible = bool(bwd) and r.Kb != 0.0
    if bwd is not None and reversible:
        params.append(('kb', r.numKb * AVOGADRO ** (order_prd - 1)))
        formula = f'({formula}) - (kb*{bwd})'
    reaction.setReversible(reversible)

    if _set_kinetic_law(reaction, formula, params, mdl):
        _write_glyph_and_style(reaction, r.path, mdl)
        mdl.reaction_id[r.path] = rid
        mdl.report.reactions += 1


# ----------------------------------------------------------------------
# MMenz -> Michaelis-Menten SBML reaction
# ----------------------------------------------------------------------
def _create_mmenz(root, mdl):
    for e in _moose.wildcardFind(root.path + '/##[0][ISA=MMenz]'):
        e = moose.element(e)
        enz = e.neighbors['enzDest']
        sub_order, sub_count = _counts(e.neighbors['sub'])
        prd_order, prd_count = _counts(e.neighbors['prd'])
        if not enz or not sub_order or not prd_order:
            mdl.report.unsupported_add(
                f'MMenz {e.path!r} missing enzyme/substrate/product; skipped')
            continue
        enz = moose.element(enz[0])
        missing = [x for x in [enz] + sub_order + prd_order
                   if x.path not in mdl.species_id]
        if missing:
            mdl.report.unsupported_add(
                f'MMenz {e.path!r} references unwritten species; skipped')
            continue
        _emit_mmenz(e, enz, sub_order, sub_count, prd_order, prd_count, mdl)


def _emit_mmenz(e, enz, sub_order, sub_count, prd_order, prd_count, mdl):
    reaction = mdl.sbml.createReaction()
    rid = mdl.ids.make(e.name)
    reaction.setId(rid)
    reaction.setName(e.name)
    reaction.setFast(False)
    reaction.setReversible(False)

    _species_reference(reaction, sub_order, sub_count, mdl.species_id, 'sub')
    _species_reference(reaction, prd_order, prd_count, mdl.species_id, 'prd')
    mref = reaction.createModifier()
    mref.setSpecies(mdl.species_id[enz.path])

    s_term = _monomial(sub_order, sub_count, mdl.species_id)
    enz_sid = mdl.species_id[enz.path]
    formula = f'kcat*{enz_sid}*{s_term}/(Km + {s_term})'
    params = [('kcat', e.kcat), ('Km', e.Km * enz.volume)]

    if _set_kinetic_law(reaction, formula, params, mdl):
        _write_glyph_and_style(reaction, e.path, mdl)
        mdl.reaction_id[e.path] = rid
        mdl.report.enz_reactions += 1


# ----------------------------------------------------------------------
# Enz -> explicit two-step complex-forming enzyme
# ----------------------------------------------------------------------
def _create_enz(root, mdl):
    for e in _moose.wildcardFind(root.path + '/##[0][ISA=Enz]'):
        e = moose.element(e)
        enz = e.neighbors['enzDest']
        cplx = e.neighbors['cplx']
        sub_order, sub_count = _counts(e.neighbors['sub'])
        prd_order, prd_count = _counts(e.neighbors['prd'])
        if not enz or not cplx or not sub_order or not prd_order:
            mdl.report.unsupported_add(
                f'Enz {e.path!r} missing enzyme/complex/substrate/product; skipped')
            continue
        enz = moose.element(enz[0])
        cplx = moose.element(cplx[0])
        missing = [x for x in [enz, cplx] + sub_order + prd_order
                   if x.path not in mdl.species_id]
        if missing:
            mdl.report.unsupported_add(
                f'Enz {e.path!r} references unwritten species; skipped')
            continue
        _emit_enz(e, enz, cplx, sub_order, sub_count, prd_order, prd_count, mdl)


def _is_function_driven(p):
    """True if p is the target of a rate- or assignment-driving Function
    (see _create_rules below) -- regardless of whether a rule actually gets
    written for it (that also needs no sub/prd participation). setConc/
    setConcInit are kkit's own real convention for an assignment-driving
    Function (see _stim_field in kkit-web's moose_graph.py, verified there
    against a genuine legacy .g-loaded SUMTOTAL) -- increment/setN cover a
    plain n-domain assignment/rate rule instead (e.g. from BioModels)."""
    return (any(moose.element(f).isA['Function'] for f in p.neighbors['increment']) or
            any(moose.element(f).isA['Function'] for f in p.neighbors['setN']) or
            any(moose.element(f).isA['Function'] for f in p.neighbors['setConc']) or
            any(moose.element(f).isA['Function'] for f in p.neighbors['setConcInit']))


def _emit_enz(e, enz, cplx, sub_order, sub_count, prd_order, prd_count, mdl):
    sid_of = mdl.species_id
    # A Function-driven enzyme (e.g. a SUMTOTAL pool used as an enzyme) is
    # written read-only, per the user's own stated semantics: its
    # functional value overrides any numerical integration that would
    # otherwise touch it, so it never appears as a reactant/product here --
    # only as a modifier, exactly like _emit_mmenz already treats its own
    # enzyme. This also avoids the SBML L3V1 4.11 conflict (a rule target
    # can't also be a reactant/product); a modifierSpeciesReference is
    # explicitly exempt.
    enz_readonly = _is_function_driven(enz)
    # Always enzyme + substrates, regardless of enz_readonly: this is the
    # AVOGADRO exponent for the rate LAW's own multiplicative structure
    # (k1*E*S..., unchanged below either way), not a statement about
    # whether E is stoichiometrically consumed -- those are independent
    # (SBML-bookkeeping vs. math), and conflating them here previously gave
    # a silently wrong k1 for every read-only enzyme (verified directly:
    # off by a factor of AVOGADRO*volume, i.e. exactly one missing NA power).
    order_sub = 1 + sum(sub_count.values())

    # Step 1: E + S <-> cplx (reversible, k1/k2, both '# units' rate consts)
    formation = mdl.sbml.createReaction()
    formation_id = mdl.ids.make(e.name + '_formation')
    formation.setId(formation_id)
    formation.setName(e.name + ' complex formation')
    formation.setFast(False)
    formation.setReversible(e.k2 != 0.0)

    if enz_readonly:
        enz_ref = formation.createModifier()
        enz_ref.setSpecies(sid_of[enz.path])
    else:
        enz_ref = formation.createReactant()
        enz_ref.setSpecies(sid_of[enz.path])
        enz_ref.setStoichiometry(1)
        enz_ref.setConstant(True)
    _species_reference(formation, sub_order, sub_count, sid_of, 'sub')
    cplx_ref = formation.createProduct()
    cplx_ref.setSpecies(sid_of[cplx.path])
    cplx_ref.setStoichiometry(1)
    cplx_ref.setConstant(True)

    s_term = _monomial(sub_order, sub_count, sid_of)
    fwd = f'k1*{sid_of[enz.path]}*{s_term}'
    formula = fwd
    params = [('k1', e.k1 * AVOGADRO ** (order_sub - 1))]
    if formation.getReversible():
        formula = f'({fwd}) - (k2*{sid_of[cplx.path]})'
        params.append(('k2', e.k2))
    ok1 = _set_kinetic_law(formation, formula, params, mdl)

    # Step 2: cplx -> (E +) P (irreversible, k3 aka kcat, intensive). E is
    # only regenerated here as a product when it isn't already read-only
    # (its rule already holds its true value at every instant, so there is
    # nothing for this reaction to stoichiometrically restore).
    catalysis = mdl.sbml.createReaction()
    catalysis_id = mdl.ids.make(e.name + '_product_formation')
    catalysis.setId(catalysis_id)
    catalysis.setName(e.name + ' product formation')
    catalysis.setFast(False)
    catalysis.setReversible(False)

    csub_ref = catalysis.createReactant()
    csub_ref.setSpecies(sid_of[cplx.path])
    csub_ref.setStoichiometry(1)
    csub_ref.setConstant(True)
    if not enz_readonly:
        enz_prd_ref = catalysis.createProduct()
        enz_prd_ref.setSpecies(sid_of[enz.path])
        enz_prd_ref.setStoichiometry(1)
        enz_prd_ref.setConstant(True)
    _species_reference(catalysis, prd_order, prd_count, sid_of, 'prd')

    ok2 = _set_kinetic_law(catalysis, f'k3*{sid_of[cplx.path]}',
                            [('k3', e.k3)], mdl)
    # Tagged on both legs (rather than relying on e.g. "formation's sole
    # product is the complex") so the reader can recognize and reassemble
    # this pair into a real Enz + complex pool -- see reader.py's
    # _identify_enz_pairs -- without having to re-derive the pattern
    # structurally. Symmetric (each leg names the other, plus the shared
    # enzyme/complex ids) so a pair survives even if normalize() or some
    # other SBML tool reorders reactions.
    if ok1:
        _write_glyph_and_style(formation, e.path, mdl)
        _write_extra_annotation(formation, [
            ('enzPair', 'formation'), ('enzyme', sid_of[enz.path]),
            ('cplx', sid_of[cplx.path]), ('pairReaction', catalysis_id)])
    if ok2:
        _write_glyph_and_style(catalysis, e.path, mdl)
        _write_extra_annotation(catalysis, [
            ('enzPair', 'catalysis'), ('enzyme', sid_of[enz.path]),
            ('cplx', sid_of[cplx.path]), ('pairReaction', formation_id)])
    stage_ids = [sid for ok, sid in
                 ((ok1, formation.getId()), (ok2, catalysis.getId())) if ok]
    if stage_ids:
        mdl.reaction_id[e.path] = stage_ids

    mdl.report.enz_reactions += int(ok1) + int(ok2)


# ----------------------------------------------------------------------
# Function-driven pools -> assignment / rate rules
# ----------------------------------------------------------------------
def _function_inputs(fn):
    """The elements feeding fn's x0, x1, ... variables, in x-index order.
    fn's own "x" is a single shared data element, not a vec of numVars
    separate ones -- moose.element(fn.x[i]).neighbors['input'] returns
    the SAME full connection list regardless of i (verified directly;
    same quirk kkit-web's own moose_graph.py._function_inputs already
    works around, see its own matching comment), so every input pool is
    read back off one single query instead, in message/connection order
    -- relying on that order matching x-index order the same way
    reader.py's own _make_function relies on it when first wiring these
    connections (enumerate(inputs.order) in slot order)."""
    if fn.numVars == 0:
        return []
    x = moose.element(fn.path + '/x')
    return [moose.element(n) for n in x.neighbors['input']]


def _classify_kind(fn, scale=None):
    """"sum"/"general"/"stim" -- mirrors kkit-web's own describe_stim
    classification (moose_graph.py's _is_plain_sum_expr), re-derived here
    rather than imported since writer.py has no dependency on that
    separate application. A Function whose own *installed* expr is
    exactly "x0+x1+...+x(n-1)" (n = however many inputs are actually
    wired) is a summation function (kkit's Sigma icon, never
    user-editable); n==0 is a genuine stimulus/pure function of t;
    anything else is a user-authored general function. Written as a
    small annotation (see _create_rules below) since a plain
    AssignmentRule's math has no way to carry this distinction on its
    own -- round-tripping it is what lets a reloaded model still show
    the right icon/editability.

    `scale`, when given (a setConc/setConcInit target's NA*volume -- see
    _create_rules' own matching comment), accounts for the one additional
    wrinkle this check has to see past: such a target's *installed*
    fn.expr isn't the clean "x0+x1+..." shape a setN-driven sum's is, but
    "(x0/scale)+(x1/scale)+..." -- kkit-web's own set_func_expr/
    _scale_func_expr pre-divides every x-token by this same factor before
    installing it, to compensate for Stoich's own internal NA*volume
    multiply back out (see _create_rules' own formula comment) -- so a
    sum driving one of these fields still needs recognizing in its
    scaled, not clean, form."""
    n = sum(1 for x in _function_inputs(fn) if x is not None)
    if n == 0:
        return 'stim'
    term = (lambda i: f'x{i}') if scale is None else (lambda i: f'(x{i}/{scale!r})')
    if fn.expr.replace(' ', '') == '+'.join(term(i) for i in range(n)):
        return 'sum'
    return 'general'


def _function_formula(fn, mdl):
    """Substitute x0,x1,... in fn.expr with the connected pool's amount*NA
    (matching the 'nOut' push convention -- see module docstring), and t
    (moose's own time token) with SBML's dedicated time symbol -- plain
    'parseL3Formula(t)' yields a dangling AST_NAME identifier reference
    instead (verified directly), since nothing in the model is actually
    named 't'; 'parseL3Formula(time)' is what yields the real
    AST_NAME_TIME csymbol. Returns a formula string, or None if some
    input is unwritten or unresolved."""
    inputs = _function_inputs(fn)
    expr = _TIME_RE.sub('time', fn.expr)

    def sub(m):
        i = int(m.group(1))
        if i >= len(inputs) or inputs[i] is None:
            raise UnsupportedModel(f'Function {fn.path!r}: x{i} has no connected input')
        elem = inputs[i]
        if elem.path not in mdl.species_id:
            raise UnsupportedModel(
                f'Function {fn.path!r}: input {elem.path!r} is not a written species')
        return f'({mdl.species_id[elem.path]}*{AVOGADRO!r})'

    try:
        return _TOKEN_RE.sub(sub, expr)
    except UnsupportedModel as exc:
        mdl.report.unsupported_add(str(exc))
        return None


def _create_rules(root, mdl):
    for p in _moose.wildcardFind(root.path + '/##[0][ISA=PoolBase]'):
        p = moose.element(p)
        if p.path not in mdl.species_id:
            continue
        rate_fns = [moose.element(f) for f in p.neighbors['increment']
                    if moose.element(f).isA['Function']]
        # (Function, dest field) pairs -- setConc/setConcInit is kkit's
        # own real convention (see _is_function_driven's own matching
        # comment); setN covers a plain n-domain assignment instead (e.g.
        # from BioModels). Both are assignment-style; kkit has no
        # rate-rule equivalent in the conc domain at all.
        assign_srcs = (
            [(moose.element(f), 'setN') for f in p.neighbors['setN']
             if moose.element(f).isA['Function']] +
            [(moose.element(f), 'setConc') for f in p.neighbors['setConc']
             if moose.element(f).isA['Function']] +
            [(moose.element(f), 'setConcInit') for f in p.neighbors['setConcInit']
             if moose.element(f).isA['Function']]
        )
        # Only a genuine stoichiometric reactant/product (sub/prd) of some
        # Reac/MMenz is a real conflict with a rule (SBML forbids a species
        # from being both) -- a pool that's ONLY ever used as an *enzyme*
        # (the 'reac' field also covers that role, via enzDest, but with no
        # stoichiometric effect) is written read-only, per _emit_enz/
        # _emit_mmenz below, so the rule can coexist with it.
        #
        # 'sub'/'prd' are fields on the Reac/MMenz/Enz side, not on Pool --
        # p.neighbors['sub']/['prd'] directly on a pool silently returns []
        # but logs a stderr "Id.Field not found" warning for every single
        # pool in the model (confirmed directly). The pool's own valid
        # field for this is 'reac' (any Reac/MMenz connected to it at
        # all, substrate/product/enzyme-destination alike); asking each of
        # *those* neighbors -- which really do have sub/prd -- whether
        # this pool is among them avoids the warning entirely. Restricted
        # to ReacBase/EnzBase specifically: 'reac' can also return a
        # Function's own input element (the x[i] a SUMTOTAL/general
        # function reads this very pool through), which has neither field
        # either, warning just the same.
        reac_neighbors = [moose.element(n) for n in p.neighbors['reac']
                           if moose.element(n).isA['ReacBase'] or moose.element(n).isA['EnzBase']]
        has_reac = any(
            p.path in {moose.element(s).path for s in n.neighbors['sub']} |
                      {moose.element(s).path for s in n.neighbors['prd']}
            for n in reac_neighbors
        )
        if not rate_fns and not assign_srcs:
            continue
        if has_reac:
            mdl.report.unsupported_add(
                f'pool {p.path!r} is both a reaction participant and Function-driven; '
                'the Function contribution was not written')
            continue
        if rate_fns and assign_srcs:
            mdl.report.unsupported_add(
                f'pool {p.path!r} has both a rate- and assignment-driving Function; '
                'only the rate rule was written')
            assign_srcs = []
        elif len(assign_srcs) > 1:
            mdl.report.unsupported_add(
                f'pool {p.path!r} has more than one assignment-driving Function; '
                'only the first was written')

        sid = mdl.species_id[p.path]
        species = mdl.sbml.getSpecies(sid)
        if rate_fns:
            formula = _function_formula(rate_fns[0], mdl)
            if formula is None:
                continue
            formula = f'({formula})/{AVOGADRO!r}'  # d(amount)/dt from dn/dt
            rule = mdl.sbml.createRateRule()
            rule.setVariable(sid)
            math = libsbml.parseL3Formula(formula)
            if math is None:
                mdl.report.unsupported_add(
                    f'rate rule for {p.path!r}: could not parse formula {formula!r}')
                continue
            rule.setMath(math)
            species.setBoundaryCondition(True)
            species.setConstant(False)
            _write_glyph_and_style(rule, rate_fns[0].path, mdl)
            mdl.report.rate_rules += 1
        elif assign_srcs:
            fn, dest_field = assign_srcs[0]
            formula = _function_formula(fn, mdl)
            if formula is None:
                continue
            if dest_field == 'setN':
                formula = f'({formula})/{AVOGADRO!r}'  # n -> amount
            else:
                # setConc/setConcInit: Stoich's own internal
                # target.N = fn_result(x_i=raw N) * NA * target.volume
                # (verified directly, Phase 1 of the AssignmentRule plan)
                # -- amount = N/NA, so the NA cancels and only the
                # target's own volume multiply remains, in place of the
                # setN case's /AVOGADRO above.
                formula = f'({formula})*{p.volume!r}'
            rule = mdl.sbml.createAssignmentRule()
            rule.setVariable(sid)
            math = libsbml.parseL3Formula(formula)
            if math is None:
                mdl.report.unsupported_add(
                    f'assignment rule for {p.path!r}: could not parse formula {formula!r}')
                continue
            rule.setMath(math)
            species.setBoundaryCondition(True)
            species.setConstant(False)
            _write_glyph_and_style(rule, fn.path, mdl)
            if dest_field != 'setN':
                scale = AVOGADRO * p.volume
                _write_extra_annotation(rule, [('kind', _classify_kind(fn, scale))])
            mdl.report.assignment_rules += 1


# ----------------------------------------------------------------------
# kkit "groups" (Neutral folders) -> SBML groups package
# ----------------------------------------------------------------------
_GROUPS_NS = 'http://www.sbml.org/sbml/level3/version1/groups/version1'


def _enclosing_group(elem):
    """Nearest enclosing Neutral ('group') ancestor of elem, stopping at
    its compartment -- None if elem sits directly in the compartment with
    no group. An Enz/MMenz's own parent is its substrate/enzyme pool, not
    a group (see name_path's matching comment in kkit-web's moose_graph.py)
    -- this is what lets its reaction(s) be listed as a member of whatever
    group that pool itself belongs to, the same way kkit's own GUI treats
    an enzyme as living wherever its parent pool lives."""
    p = moose.element(elem).parent
    while p is not None and p.path != '/' and not p.isA['ChemCompt']:
        if p.className == 'Neutral':
            return p
        p = p.parent
    return None


def _create_groups(root, mdl):
    # Scoped to each compartment's own subtree, not the whole model root --
    # root.path + '/##[CLASS=Neutral]' also matches unrelated Neutral
    # folders outside any compartment (e.g. a legacy .g file's own
    # /graphs/conc1 plot-table container), which are not kkit "groups" at
    # all and have no PoolBase/Reac/EnzBase members an SBML group could
    # ever reference.
    group_elems = [moose.element(g) for comp_path in mdl.compartment_id
                   for g in _moose.wildcardFind(comp_path + '/##[CLASS=Neutral]')]
    if not group_elems:
        return
    group_id = {g.path: mdl.ids.make(g.name) for g in group_elems}

    mplugin = mdl.sbml.getPlugin('groups')
    sbml_group = {}
    for g in group_elems:
        grp = mplugin.createGroup()
        grp.setId(group_id[g.path])
        grp.setName(g.name)
        grp.setKind('collection')
        _write_glyph_and_style(grp, g.path, mdl)
        sbml_group[g.path] = grp

    def _add_member(grp, sid):
        grp.createMember().setIdRef(sid)

    for g in group_elems:
        grp = sbml_group[g.path]
        for child in g.children:
            child = moose.element(child)
            if child.path in mdl.species_id:
                _add_member(grp, mdl.species_id[child.path])
            elif child.path in mdl.reaction_id:
                for sid in [mdl.reaction_id[child.path]] if isinstance(
                        mdl.reaction_id[child.path], str) else mdl.reaction_id[child.path]:
                    _add_member(grp, sid)
            elif child.path in group_id:
                _add_member(grp, group_id[child.path])
            elif child.className != 'Annotator':
                mdl.report.unsupported_add(
                    f'group {g.path!r} member {child.path!r} ({child.className}) '
                    'has no SBML representation; omitted from the group')

    # Enz/MMenz reactions are never a group's own *direct* child (they're
    # nested one level deeper, under their substrate/enzyme pool) -- listed
    # here as members of whichever group that pool belongs to, same as the
    # old moose.SBML.writeSBML did.
    for path, rid in mdl.reaction_id.items():
        elem = moose.element(path)
        if elem.className not in ('Enz', 'MMenz'):
            continue
        g = _enclosing_group(elem)
        if g is None or g.path not in sbml_group:
            continue
        for sid in [rid] if isinstance(rid, str) else rid:
            _add_member(sbml_group[g.path], sid)


# ----------------------------------------------------------------------
# public entry point
# ----------------------------------------------------------------------
def _set_model_history(model, created, modified, creator):
    """Standard SBML ModelHistory (Dublin-Core RDF: dcterms:creator/
    created/modified) -- the canonical, widely-recognized way to carry a
    model's creation/modification timestamps, as opposed to a custom
    annotation only moose itself understands. Requires at least one
    ModelCreator with BOTH familyName and givenName set to be considered
    valid by libsbml (verified directly: model.setModelHistory() fails
    with LIBSBML_INVALID_OBJECT otherwise, even with only one of the two
    set) and a metaid on the model (the RDF block's own rdf:about
    anchor) -- both set here rather than left to the caller. The caller
    (e.g. kkit-web) only ever has a single free-text creator string, not
    separate given/family names, so the same string fills both rather
    than guessing a split that could mangle a real name."""
    if not model.isSetMetaId():
        model.setMetaId('meta_' + model.getId())
    h = libsbml.ModelHistory()
    c = libsbml.ModelCreator()
    c.setFamilyName(creator or 'Unknown')
    c.setGivenName(creator or 'Unknown')
    h.addCreator(c)
    h.setCreatedDate(libsbml.Date(created or modified))
    h.setModifiedDate(libsbml.Date(modified or created))
    model.setModelHistory(h)


def write(modelpath, filepath, report=None, notes=None, extra_annotation=None,
          created=None, modified=None, creator=None):
    if not _moose.exists(modelpath):
        raise UnsupportedModel(f'no such moose element: {modelpath!r}')
    restoreXreacs(modelpath)  # undo any fixXreacs proxy split before mapping
    root = moose.element(modelpath)

    if report is None:
        report = WriteReport(modelpath=modelpath, filepath=filepath)

    diffusive = _any_diffusive(root)
    # Scoped to compartment subtrees only -- see _create_groups' own
    # comment on why root.path + '/##[CLASS=Neutral]' is too broad (it
    # also matches a legacy .g file's /graphs/conc1 plot-table folder).
    has_groups = any(
        _moose.wildcardFind(moose.element(comp).path + '/##[CLASS=Neutral]')
        for comp in _moose.wildcardFind(root.path + '/##[0][ISA=ChemCompt]'))
    # 'render' is gated on an actual need (same reasoning as 'spatial'/
    # 'groups' below) -- 'layout' is registered unconditionally: almost
    # every real kkit-web model has position data on nearly everything,
    # and an unused Layout block (zero glyphs) is harmless either way.
    has_colors = _any_colored_or_flipped(root)
    xmlns = libsbml.SBMLNamespaces(3, 1)
    # Registered unconditionally (unlike 'spatial'/'groups'/'render',
    # which are real libsbml packages with their own plugins, gated
    # behind an actual need) -- 'moose' is a plain custom annotation
    # namespace, declared the same way the old moose.SBML.writeSBML did,
    # so every _write_extra_annotation call below resolves its own
    # <moose:...> tags correctly regardless of what else is in the model.
    xmlns.addNamespace(_MOOSE_NS, 'moose')
    xmlns.addNamespace(_LAYOUT_NS, 'layout')
    if diffusive:
        # Must be registered before the document is constructed (mirrors
        # writeSBML.py's 'groups' package registration): a namespace added
        # after construction does not instantiate the package's plugins.
        xmlns.addNamespace(_SPATIAL_NS, 'spatial')
    if has_groups:
        xmlns.addNamespace(_GROUPS_NS, 'groups')
    if has_colors:
        xmlns.addNamespace(_RENDER_NS, 'render')
    doc = libsbml.SBMLDocument(xmlns)
    if diffusive:
        # The spatial package spec mandates required="true" (it changes the
        # model's meaning), unlike most L3 packages.
        doc.setPackageRequired('spatial', True)
    doc.setPackageRequired('layout', False)
    if has_groups:
        # Groups package: purely a membership list, no bearing on the
        # model's actual meaning to a non-aware tool -- required="false",
        # matching the old moose.SBML.writeSBML.
        doc.setPackageRequired('groups', False)
    if has_colors:
        doc.setPackageRequired('render', False)
    model = doc.createModel()
    model.setId(_ID_RE.sub('_', root.name) or 'model')
    model.setTimeUnits('second')
    model.setExtentUnits('mole')
    model.setSubstanceUnits('mole')

    ud = model.createUnitDefinition()
    ud.setId('m3')
    u = ud.createUnit()
    u.setKind(libsbml.UNIT_KIND_METRE)
    u.setExponent(3)
    u.setScale(0)
    u.setMultiplier(1)
    model.setVolumeUnits('m3')

    layout_ns = libsbml.LayoutPkgNamespaces(3, 1, 1)
    layout = model.getPlugin('layout').createLayout()
    layout.setId('layout1')
    # Advisory only (no reader, moose's own or otherwise, depends on it
    # being accurate) -- a fixed, generous default rather than a real
    # bounding-box-of-everything computation.
    layout.setDimensions(libsbml.Dimensions(layout_ns, 1000, 1000))

    mdl = _Model(model, report, layout, layout_ns)
    _create_compartments(root, mdl)
    _create_species(root, mdl)
    if diffusive:
        _write_diffusion(root, mdl)
    _create_reactions(root, mdl)
    _create_mmenz(root, mdl)
    _create_enz(root, mdl)
    _create_rules(root, mdl)
    if has_groups:
        _create_groups(root, mdl)
    if diffusive:
        _mark_reactions_local(mdl)

    if notes is not None:
        model.setNotes(notes)
    if extra_annotation is not None:
        # A complete, already-namespaced annotation block (e.g.
        # '<kkit:info xmlns:kkit="...">...</kkit:info>') supplied verbatim
        # by the caller -- MOOSE itself has no notion of kkit-web's own
        # namespace or tag shapes, this is a pure passthrough so an
        # application-level caller can ride its own custom, app-specific
        # metadata (plot windows, run settings, ...) through the same
        # write() call instead of re-parsing and re-serializing the whole
        # document afterward just to splice one model-level annotation in.
        # Must run BEFORE _set_model_history below: setAnnotation()
        # replaces the model's whole annotation node, whereas
        # setModelHistory() appends its own RDF block into whatever
        # annotation node already exists (verified directly) -- the
        # other order silently wipes the just-added ModelHistory.
        model.setAnnotation(extra_annotation)
    if created is not None or modified is not None:
        _set_model_history(model, created, modified, creator)

    if libsbml.writeSBMLToFile(doc, filepath) != 1:
        raise UnsupportedModel(f'libsbml failed to write {filepath!r}')
    return report
