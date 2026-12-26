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

# ----------------------------------------------------------------------
# GUI layout (position/color) round-trip
# ----------------------------------------------------------------------
# Every compartment/species/reaction optionally carries a moose.Annotator
# child ("<path>/info") holding x/y/color/textColor (and, for a
# compartment, width/height) -- purely GUI metadata with no bearing on
# simulation, but worth round-tripping faithfully so a model saved from a
# GUI and reloaded still looks the way it was left. Written/read in the
# same "moose" namespace and <moose:ModelAnnotation> shape the old
# moose.SBML.writeSBML/readSBML (pre-moose.io.sbml) used, so a file this
# writes is still readable by anything expecting that shape, and -- read
# side -- a file saved by THAT older writer still restores correctly
# here.
_MOOSE_NS = 'http://www.moose.ncbs.res.in'


def _wrap_notes_xhtml(text):
    """Plain text -> a valid SBML <notes> element (an XHTML fragment, as
    the spec requires). Every SBase (species/reaction/compartment/...) has
    its own native notes child -- this is the canonical place for
    free-text notes, not a custom annotation field, so a file this writes
    is directly readable by any SBML-aware tool, not just moose."""
    escaped = _xml_escape(text).replace('\n', '<br/>')
    return f'<notes><body xmlns="http://www.w3.org/1999/xhtml"><p>{escaped}</p></body></notes>'


def _write_layout_annotation(sbml_obj, moose_path, extra_fields=None):
    info_path = moose_path + '/info'
    fields = []
    if _moose.exists(info_path):
        info = moose.element(info_path)
        # Numeric fields use repr() for full float precision (str() can
        # truncate); color fields are already plain strings, so repr() would
        # wrongly wrap them in quotes.
        fields = [('xCord', repr(info.x)), ('yCord', repr(info.y))]
        if info.color:
            fields.append(('bgColor', info.color))
        if info.textColor:
            fields.append(('textColor', info.textColor))
        if info.width and info.height:
            fields += [('width', repr(info.width)), ('height', repr(info.height))]
        if info.notes:
            sbml_obj.setNotes(_wrap_notes_xhtml(info.notes))
    if extra_fields:
        fields += list(extra_fields)
    if not fields:
        return
    body = ''.join(f'<moose:{name}>{value}</moose:{name}>' for name, value in fields)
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

    def __init__(self, sbml_model, report):
        self.sbml = sbml_model
        self.report = report
        self.ids = _Ids()
        self.compartment_id = {}   # moose ChemCompt path -> SBML compartment id
        self.species_id = {}       # moose Pool/BufPool path -> SBML species id
        self.reaction_id = {}      # moose Reac/MMenz/Enz path -> SBML reaction id (Enz: list of 1-2)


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
        _write_layout_annotation(sc, c.path)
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
        _write_layout_annotation(sp, p.path, extra_fields=[('enzComplex', '1')] if is_cplx else None)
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
        _write_layout_annotation(reaction, r.path)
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
        _write_layout_annotation(reaction, e.path)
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
    written for it (that also needs no sub/prd participation)."""
    return (any(moose.element(f).isA['Function'] for f in p.neighbors['increment']) or
            any(moose.element(f).isA['Function'] for f in p.neighbors['setN']))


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
        _write_layout_annotation(formation, e.path, extra_fields=[
            ('enzPair', 'formation'), ('enzyme', sid_of[enz.path]),
            ('cplx', sid_of[cplx.path]), ('pairReaction', catalysis_id)])
    if ok2:
        _write_layout_annotation(catalysis, e.path, extra_fields=[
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
    """The elements feeding fn's x0, x1, ... variables, in x-index order --
    each x[i] is fed by exactly one 'nOut'->'input' connection (see
    reader.py's _Inputs / _make_function)."""
    inputs = []
    for i in range(fn.numVars):
        neigh = moose.element(fn.x[i]).neighbors['input']
        inputs.append(moose.element(neigh[0]) if neigh else None)
    return inputs


def _function_formula(fn, mdl):
    """Substitute x0,x1,... in fn.expr with the connected pool's amount*NA
    (matching the 'nOut' push convention -- see module docstring), returning
    a formula string, or None if some input is unwritten or unresolved."""
    inputs = _function_inputs(fn)
    expr = fn.expr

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
        assign_fns = [moose.element(f) for f in p.neighbors['setN']
                      if moose.element(f).isA['Function']]
        # Only a genuine stoichiometric reactant/product (sub/prd) of some
        # Reac/MMenz is a real conflict with a rule (SBML forbids a species
        # from being both) -- a pool that's ONLY ever used as an *enzyme*
        # (the 'reac' field also covers that role, via enzDest, but with no
        # stoichiometric effect) is written read-only, per _emit_enz/
        # _emit_mmenz below, so the rule can coexist with it.
        has_reac = bool(p.neighbors['sub']) or bool(p.neighbors['prd'])
        if not rate_fns and not assign_fns:
            continue
        if has_reac:
            mdl.report.unsupported_add(
                f'pool {p.path!r} is both a reaction participant and Function-driven; '
                'the Function contribution was not written')
            continue
        if rate_fns and assign_fns:
            mdl.report.unsupported_add(
                f'pool {p.path!r} has both a rate- and assignment-driving Function; '
                'only the rate rule was written')
            assign_fns = []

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
            _write_layout_annotation(rule, rate_fns[0].path)
            mdl.report.rate_rules += 1
        elif assign_fns:
            formula = _function_formula(assign_fns[0], mdl)
            if formula is None:
                continue
            formula = f'({formula})/{AVOGADRO!r}'  # n -> amount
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
            _write_layout_annotation(rule, assign_fns[0].path)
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
        _write_layout_annotation(grp, g.path)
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
    xmlns = libsbml.SBMLNamespaces(3, 1)
    # Registered unconditionally (unlike 'spatial'/'groups', which are real
    # libsbml packages with their own plugins, gated behind an actual
    # need) -- 'moose' is a plain custom annotation namespace, declared the
    # same way the old moose.SBML.writeSBML did, so every
    # _write_layout_annotation call below resolves its own <moose:...>
    # tags correctly regardless of what else is in the model.
    xmlns.addNamespace(_MOOSE_NS, 'moose')
    if diffusive:
        # Must be registered before the document is constructed (mirrors
        # writeSBML.py's 'groups' package registration): a namespace added
        # after construction does not instantiate the package's plugins.
        xmlns.addNamespace(_SPATIAL_NS, 'spatial')
    if has_groups:
        xmlns.addNamespace(_GROUPS_NS, 'groups')
    doc = libsbml.SBMLDocument(xmlns)
    if diffusive:
        # The spatial package spec mandates required="true" (it changes the
        # model's meaning), unlike most L3 packages.
        doc.setPackageRequired('spatial', True)
    if has_groups:
        # Groups package: purely a membership list, no bearing on the
        # model's actual meaning to a non-aware tool -- required="false",
        # matching the old moose.SBML.writeSBML.
        doc.setPackageRequired('groups', False)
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

    mdl = _Model(model, report)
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
