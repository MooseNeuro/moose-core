# reader.py --- clean-room SBML reader for MOOSE
#
# Reads standard SBML (targeting the curated BioModels corpus) and builds a
# MOOSE chemical model that can be simulated. Reactions whose kinetic law is
# recognized as mass-action / Michaelis-Menten map to native Reac / MMenz;
# everything else (arbitrary rate laws, rate rules, assignment rules) is
# compiled to MOOSE ``Function`` objects that feed the same ODE solver. See
# the package docstring for the overall design.

import os
import re
from xml.sax.saxutils import unescape as _xml_unescape

import libsbml
from moose import _moose

from ..base import ModelLoadError
from . import units
from .common import participants
from .identify import identify
from .mathconv import to_exprtk, UnsupportedMath
from .normalize import normalize
from .report import LoadReport


class SBMLValidationError(Exception):
    pass


# ----------------------------------------------------------------------
# GUI layout (position/size/color) round-trip -- current writer.py emits
# standard Layout/Render (see its own _create_glyph/_write_style); this
# old custom-annotation shape is kept read-only, as a fallback for a file
# saved before that migration (still used for 'enzComplex', which has no
# canonical home either way -- see writer.py's _write_extra_annotation).
# ----------------------------------------------------------------------
def _read_layout_annotation(sbml_obj):
    """{'xCord': '1.0', 'yCord': ..., 'bgColor': ..., ...} from a
    <moose:ModelAnnotation> child of sbml_obj's own <annotation>, or {} if
    there is none -- same XMLNode-tree walk the old moose.SBML.readSBML
    used (getObjAnnotation), so a file saved by either writer reads back
    the same way here."""
    anno = sbml_obj.getAnnotation()
    if anno is None:
        return {}
    fields = {}
    for ch in range(anno.getNumChildren()):
        child = anno.getChild(ch)
        if child.getPrefix() != 'moose' or child.getName() != 'ModelAnnotation':
            continue
        for gch in range(child.getNumChildren()):
            grandchild = child.getChild(gch)
            if grandchild.getNumChildren() == 1:
                fields[grandchild.getName()] = grandchild.getChild(0).toXMLString()
    return fields


_NOTES_BODY_RE = re.compile(r'<body[^>]*>\s*<p>(.*?)</p>\s*</body>', re.DOTALL)


def _read_notes_text(sbml_obj):
    """Plain text from sbml_obj's own native <notes> (the XHTML-wrapped
    shape writer.py's _wrap_notes_xhtml produces), or '' if there is none
    -- see writer.py's own matching comment for why per-object notes live
    in native <notes>, not the custom moose:ModelAnnotation block."""
    notes_xml = sbml_obj.getNotesString()
    if not notes_xml:
        return ''
    m = _NOTES_BODY_RE.search(notes_xml)
    if not m:
        return ''
    # libsbml re-escapes quotes/apostrophes in notes text beyond the bare
    # &/</> the writer itself escapes, so undo that here too.
    return _xml_unescape(
        m.group(1).replace('<br/>', '\n'), {'&quot;': '"', '&apos;': "'"})


def _find_glyph(sbml_obj):
    """The Layout-package glyph representing sbml_obj in its own model's
    first Layout, or None if there isn't one (a file saved before the
    Layout/Render migration, or by a tool that doesn't write Layout at
    all) -- see writer.py's own matching _create_glyph for the write
    side and why each SBML type maps to the glyph kind it does."""
    model = sbml_obj.getModel()
    if model is None:
        return None
    lplug = model.getPlugin('layout')
    if lplug is None or lplug.getNumLayouts() == 0:
        return None
    layout = lplug.getLayout(0)
    typecode = sbml_obj.getTypeCode()
    sid = sbml_obj.getId() if sbml_obj.isSetId() else None
    if typecode == libsbml.SBML_COMPARTMENT and sid:
        for i in range(layout.getNumCompartmentGlyphs()):
            g = layout.getCompartmentGlyph(i)
            if g.getCompartmentId() == sid:
                return g
    elif typecode == libsbml.SBML_SPECIES and sid:
        for i in range(layout.getNumSpeciesGlyphs()):
            g = layout.getSpeciesGlyph(i)
            if g.getSpeciesId() == sid:
                return g
    elif typecode == libsbml.SBML_REACTION and sid:
        for i in range(layout.getNumReactionGlyphs()):
            g = layout.getReactionGlyph(i)
            if g.getReactionId() == sid:
                return g
    else:
        metaid = sbml_obj.getMetaId() if sbml_obj.isSetMetaId() else None
        for i in range(layout.getNumGeneralGlyphs()):
            g = layout.getGeneralGlyph(i)
            if sid and g.isSetReferenceId() and g.getReferenceId() == sid:
                return g
            if metaid and g.isSetMetaIdRef() and g.getMetaIdRef() == metaid:
                return g
    return None


def _find_style(sbml_obj, glyph_id):
    """The Render-package Style whose idList names glyph_id, or None."""
    layout = sbml_obj.getModel().getPlugin('layout').getLayout(0)
    rplug = layout.getPlugin('render')
    if rplug is None:
        return None
    for i in range(rplug.getNumLocalRenderInformationObjects()):
        ri = rplug.getListOfLocalRenderInformation().get(i)
        for j in range(ri.getNumLocalStyles()):
            style = ri.getLocalStyle(j)
            if style.isInIdList(glyph_id):
                return style
    return None


def _apply_layout_annotation(sbml_obj, moose_path):
    fields = _read_layout_annotation(sbml_obj)
    notes_text = _read_notes_text(sbml_obj)
    glyph = _find_glyph(sbml_obj)
    if not fields and not notes_text and glyph is None:
        return
    info = _moose.Annotator(moose_path + '/info')
    if notes_text:
        info.notes = notes_text
    if glyph is not None:
        bb = glyph.getBoundingBox()
        info.x = bb.getX()
        info.y = bb.getY()
        info.width = bb.getWidth()
        info.height = bb.getHeight()
        style = _find_style(sbml_obj, glyph.getId())
        if style is not None:
            rg = style.getGroup()
            if rg.isSetFillColor():
                info.color = rg.getFillColor()
            if rg.isSetStroke():
                info.textColor = rg.getStroke()
            if style.isSetName():
                # 'flip=1;side=top' -- see writer.py's own _write_style
                # comment for why this rides on the plain Style 'name'
                # attribute rather than RenderGroup's broken 'transform'.
                for token in style.getName().split(';'):
                    key, _, value = token.partition('=')
                    if key == 'flip':
                        info.flipped = value == '1'
                    elif key == 'side':
                        info.parentSide = value
    else:
        # Fall back to the old custom moose:xCord/yCord/... annotation --
        # a file saved before the Layout/Render migration still restores
        # correctly here.
        if 'xCord' in fields:
            info.x = float(fields['xCord'])
        if 'yCord' in fields:
            info.y = float(fields['yCord'])
        if 'bgColor' in fields:
            info.color = fields['bgColor']
        if 'textColor' in fields:
            info.textColor = fields['textColor']
        if 'width' in fields and 'height' in fields:
            info.width = float(fields['width'])
            info.height = float(fields['height'])
    if fields.get('enzComplex') == '1':
        # No Enz element exists to nest this pool under post-reload (see
        # writer.py's matching comment) -- kkit-web's own is_enz_complex()
        # is taught to recognize this marker (the 'icon' field is otherwise
        # unused by kkit-web) as a second, non-structural signal to hide
        # this pool and its edges from the GUI.
        info.icon = 'enzComplex'


class _Context:
    def __init__(self, root, report):
        self.root = root
        self.report = report
        self.compartment = {}       # sid -> CubeMesh
        self.comp_size = {}         # sid -> SBML size value (SBML units)
        self.comp_vol_m3 = {}       # sid -> compartment volume in m^3
        self.species = {}           # sid -> Pool/BufPool
        self.species_info = {}      # sid -> {'comp', 'substance_units', 'boundary', 'constant'}
        self.const_param = {}       # sid -> float (constant global parameters)
        self.variable = {}          # sid -> Pool/BufPool proxy holding a raw scalar value
        self.assign_targets = set() # ids on the LHS of an assignment rule
        self.rate_targets = set()   # ids on the LHS of a rate rule
        self.subst_factor = units.AVOGADRO
        self.unsupported_xcompt = False  # non-native cross-compartment coupling seen
        self.member_parent_path = {}  # species/reaction SBML id -> live group path to parent it under
        self.enz_pairs = []          # [{'formation', 'catalysis', 'enzyme', 'cplx'}], see _identify_enz_pairs
        self.skip_species = set()    # SBML species ids _create_species must not create as plain pools
        self.skip_reactions = set()  # SBML reaction ids _create_reactions must not process as plain Reac/MMenz


# ----------------------------------------------------------------------
# per-Function input bookkeeping
# ----------------------------------------------------------------------
class _Inputs:
    """Collects the ordered list of MOOSE elements feeding one Function's
    x[] inputs, and hands out the exprtk token for each referenced symbol.

    Feeding a pool's value into a Function is done by connecting the pool's
    'nOut' to the Function's x[i] 'input' -- this looks like a push from a
    SrcFinfo that (per PoolBase.cpp) is otherwise only the reply half of the
    'reac' SharedFinfo pair with a Reac/Enz, but it is the convention
    ReadKkit.cpp's buildSumTotal uses (and the only one Stoich recognizes):
    when the Function and the pool it feeds are both compiled into the same
    Stoich (stoich.reacSystemPath spans both), Stoich's own compile step finds
    this exact 'x'/'nOut' wiring and absorbs the Function into an internal
    FuncTerm it drives directly -- bypassing the Function's own Clock tick
    entirely (confirmed: the live Function's .tick/.value stay at -2/0.0 after
    compile, yet the target pool tracks the correct value every step). A
    y-variable/'requestOut' pull (Table2's own convention) does NOT get this
    treatment and silently never updates the target under a real solver."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.order = []          # list of moose elements (connected via nOut)
        self._index = {}         # id(elem) -> x index

    def _slot(self, elem):
        key = elem.path
        if key not in self._index:
            self._index[key] = len(self.order)
            self.order.append(elem)
        return self._index[key]

    def species_token(self, sid):
        info = self.ctx.species_info[sid]
        k = self._slot(self.ctx.species[sid])
        amount = f'x{k}/{self.ctx.subst_factor!r}'  # substance units
        if info['substance_units']:
            return f'({amount})'
        size = self.ctx.comp_size[info['comp']]
        return f'(({amount})/{size!r})'  # concentration in SBML units

    def variable_token(self, sid):
        k = self._slot(self.ctx.variable[sid])
        return f'x{k}'  # raw scalar (parameter-like), no unit scaling


def _resolver(inputs):
    ctx = inputs.ctx

    def resolve(name):
        if name in ctx.species:
            return inputs.species_token(name)
        if name in ctx.const_param:
            return repr(ctx.const_param[name])
        if name in ctx.compartment:
            return repr(ctx.comp_size[name])
        if name in ctx.variable:
            return inputs.variable_token(name)
        raise UnsupportedMath(f'unresolved symbol {name!r}')

    return resolve


def _make_function(path, expr, inputs):
    fn = _moose.Function(path)
    fn.expr = expr
    for i, elem in enumerate(inputs.order):
        _moose.connect(elem, 'nOut', fn.x[i], 'input')
    return fn


# ----------------------------------------------------------------------
# passes
# ----------------------------------------------------------------------
def _create_compartments(model, ctx):
    for i in range(model.getNumCompartments()):
        comp = model.getCompartment(i)
        sid = comp.getId()
        mesh = _moose.CubeMesh(f'{ctx.root.path}/{sid}')
        mesh.volume = units.volume(comp)
        _apply_layout_annotation(comp, mesh.path)
        ctx.compartment[sid] = mesh
        ctx.comp_size[sid] = comp.getSize() if comp.isSetSize() else 1.0
        ctx.comp_vol_m3[sid] = mesh.volume


# ----------------------------------------------------------------------
# kkit "groups" (Neutral folders) -- SBML groups package -> ctx.member_parent_path
# ----------------------------------------------------------------------
def _group_compartment(gid, members_by_group, model, visited):
    """The SBML compartment id a group ultimately sits in, inferred from
    any species/reaction member it has (recursing into nested sub-group
    members when it has none of its own) -- a <group> has no compartment
    attribute of its own in the groups package."""
    if gid in visited:
        return None
    visited.add(gid)
    for ref in members_by_group.get(gid, ()):
        sp = model.getSpecies(ref)
        if sp is not None:
            return sp.getCompartment()
        r = model.getReaction(ref)
        if r is not None:
            for ref_list in (r.getListOfReactants(), r.getListOfProducts()):
                if ref_list.size() > 0:
                    sp2 = model.getSpecies(ref_list.get(0).getSpecies())
                    if sp2 is not None:
                        return sp2.getCompartment()
        if ref in members_by_group:
            comp = _group_compartment(ref, members_by_group, model, visited)
            if comp is not None:
                return comp
    return None


def _read_groups(model, ctx):
    """Reads the SBML groups package (if any) and recreates the live
    Neutral folder hierarchy it describes, populating
    ctx.member_parent_path (species/reaction SBML id -> live path of the
    Neutral it should be created directly under) for _create_species/
    _create_reactions to consult instead of unconditionally parenting
    straight to the compartment. See writer.py's _create_groups for the
    matching write side -- a group's own nesting is expressed exactly like
    species membership, a <member> idRef pointing at another group's id."""
    plugin = model.getPlugin('groups')
    if plugin is None:
        return
    groups = [plugin.getGroup(i) for i in range(plugin.getNumGroups())]
    if not groups:
        return
    group_ids = {g.getId() for g in groups}
    members_by_group = {}
    parent_group = {}  # member id (species/reaction/group) -> its immediate parent group id
    for g in groups:
        refs = [g.getListOfMembers().get(m).getIdRef() for m in range(g.getNumMembers())]
        members_by_group[g.getId()] = refs
        for ref in refs:
            parent_group[ref] = g.getId()

    group_by_id = {g.getId(): g for g in groups}
    group_path = {}

    def _create_one(gid):
        if gid in group_path:
            return group_path[gid]
        g = group_by_id[gid]
        parent_gid = parent_group.get(gid)
        if parent_gid is not None and parent_gid in group_by_id:
            parent_path = _create_one(parent_gid)
        else:
            comp_sid = _group_compartment(gid, members_by_group, model, set())
            comp = ctx.compartment.get(comp_sid) if comp_sid else None
            if comp is None:
                # No locatable compartment (e.g. an empty group with no
                # species/reaction members anywhere in its subtree) --
                # falls back to the model root rather than being dropped.
                parent_path = ctx.root.path
            else:
                parent_path = comp.path
        name = g.getName() or gid
        neutral = _moose.Neutral(f'{parent_path}/{name}')
        _apply_layout_annotation(g, neutral.path)
        group_path[gid] = neutral.path
        return neutral.path

    for gid in group_ids:
        _create_one(gid)

    for ref, parent_gid in parent_group.items():
        if ref not in group_ids:
            ctx.member_parent_path[ref] = group_path[parent_gid]


# ----------------------------------------------------------------------
# explicit-complex Enz reconstruction -- see writer.py's _emit_enz for the
# matching write side and the 'enzPair'/'enzyme'/'cplx'/'pairReaction'
# annotation fields this reads back
# ----------------------------------------------------------------------
def _identify_enz_pairs(model, ctx):
    """Finds formation/catalysis reaction pairs the writer tagged, and
    populates ctx.enz_pairs/skip_species/skip_reactions so _create_species
    never creates the complex as a plain top-level species (it is instead
    created directly under the Enz element _create_enz_pairs builds) and
    _create_reactions leaves both legs alone rather than also emitting them
    as plain Reacs. Pure annotation-text lookup -- no live moose state
    needed yet, so this can run before any species/reactions exist."""
    seen = set()
    for r in range(model.getNumReactions()):
        reac = model.getReaction(r)
        rid = reac.getId()
        if rid in seen:
            continue
        fields = _read_layout_annotation(reac)
        if fields.get('enzPair') != 'formation':
            continue
        pair_rid = fields.get('pairReaction')
        partner = model.getReaction(pair_rid) if pair_rid else None
        if partner is None:
            continue
        partner_fields = _read_layout_annotation(partner)
        if partner_fields.get('enzPair') != 'catalysis':
            continue
        enz_sid = fields.get('enzyme')
        cplx_sid = fields.get('cplx')
        if not enz_sid or not cplx_sid:
            continue
        seen.add(rid)
        seen.add(pair_rid)
        ctx.enz_pairs.append({
            'formation': reac, 'catalysis': partner,
            'enzyme': enz_sid, 'cplx': cplx_sid,
        })
        ctx.skip_species.add(cplx_sid)
        ctx.skip_reactions.add(rid)
        ctx.skip_reactions.add(pair_rid)


def _create_species(model, ctx):
    for i in range(model.getNumSpecies()):
        sp = model.getSpecies(i)
        sid = sp.getId()
        if sid in ctx.skip_species:
            continue
        comp_sid = sp.getCompartment()
        parent_path = ctx.member_parent_path.get(sid, ctx.compartment[comp_sid].path)
        boundary = sp.getBoundaryCondition()
        constant = sp.getConstant()
        # BufPool if the value is held/assigned (constant, boundary, or set by
        # an assignment rule); Pool if it is integrated (by reactions or a rate
        # rule). A rate rule wins even over boundaryCondition.
        held = (constant or boundary or sid in ctx.assign_targets)
        cls = _moose.BufPool if held and sid not in ctx.rate_targets else _moose.Pool
        pool = cls(f'{parent_path}/{sid}')
        pool.nInit = units.species_ninit(sp, model.getCompartment(comp_sid), ctx.subst_factor)
        _apply_layout_annotation(sp, pool.path)
        ctx.species[sid] = pool
        ctx.species_info[sid] = {
            'comp': comp_sid,
            'substance_units': sp.getHasOnlySubstanceUnits(),
            'boundary': boundary,
            'constant': constant,
        }


def _create_parameters(model, ctx):
    """Constant parameters fold to literals; a parameter driven by a rule
    becomes a 'variable' proxy pool (Pool if rate-ruled so it integrates,
    BufPool if assignment-ruled so it is overwritten each step). Proxies live
    inside the first compartment so they fall within a solver's scope."""
    host = next(iter(ctx.compartment.values())).path
    for i in range(model.getNumParameters()):
        prm = model.getParameter(i)
        sid = prm.getId()
        value = prm.getValue() if prm.isSetValue() else 0.0
        if sid in ctx.rate_targets:
            proxy = _moose.Pool(f'{host}/{sid}')
            proxy.nInit = value
            ctx.variable[sid] = proxy
        elif sid in ctx.assign_targets:
            proxy = _moose.BufPool(f'{host}/{sid}')
            proxy.nInit = value
            ctx.variable[sid] = proxy
        else:
            ctx.const_param[sid] = value


def _read_diffusion(model, ctx):
    """Read SBML-spatial diffusion coefficients into pool.diffConst.

    In the SBML Level 3 *spatial* package a diffusion constant is a Parameter
    carrying a DiffusionCoefficient that names the species it applies to. We
    copy the (isotropic) value onto the MOOSE pool so it is not lost. NOTE: this
    only takes physical effect once the spatial *geometry* is turned into a
    multi-voxel mesh -- until then every compartment is a single well-mixed
    voxel and diffConst is inert. That geometry mapping is not built yet, so a
    spatial model is reported as simulated well-mixed."""
    plug = model.getPlugin('spatial')
    if plug is None:
        return
    for i in range(model.getNumParameters()):
        p = model.getParameter(i)
        sp = p.getPlugin('spatial')
        if sp is None or not sp.isSetDiffusionCoefficient():
            continue
        dc = sp.getDiffusionCoefficient()
        sid = dc.getVariable()
        pool = ctx.species.get(sid)
        if pool is None:
            continue
        if dc.getType() != libsbml.SPATIAL_DIFFUSIONKIND_ISOTROPIC:
            ctx.report.unsupported_add(
                f'anisotropic/tensor diffusion for {sid!r} reduced to isotropic')
        pool.diffConst = p.getValue() if p.isSetValue() else 0.0
    geom = plug.getGeometry() if plug.isSetGeometry() else None
    if geom is not None and geom.getNumGeometryDefinitions() > 0:
        ctx.report.unsupported_add(
            'SBML-spatial geometry (coordinate systems / domains) is not mapped '
            'to a MOOSE mesh yet; the model is simulated well-mixed and '
            'diffusion constants have no spatial effect')


def _classify_rules(model, ctx):
    for i in range(model.getNumRules()):
        rule = model.getRule(i)
        if rule.isAssignment():
            ctx.assign_targets.add(rule.getVariable())
        elif rule.isRate():
            ctx.rate_targets.add(rule.getVariable())


def _reac_compartments(reac, ctx):
    """Set of compartment-ids the reaction's substrates and products live in."""
    subs, prds, _ = participants(reac)
    comps = set()
    for sid, _ in list(subs) + list(prds):
        info = ctx.species_info.get(sid)
        if info is not None:
            comps.add(info['comp'])
    return comps


def _reaction_home(reac, ctx):
    """(mesh, compartment-id) the reaction is created in. For a single-
    compartment reaction that is its compartment; for a cross-compartment
    reaction the smallest-volume participating compartment -- the numerically
    stable placement recommended by moose-examples/crossComptSimpleReac. The
    rate constants are set in volume-independent number space (see
    _num_massaction), so this choice does not affect the kinetics."""
    comps = _reac_compartments(reac, ctx)
    if not comps:
        return None, None
    cid = min(comps, key=lambda c: ctx.comp_vol_m3[c])
    return ctx.compartment[cid], cid


def _elem_compartment(elem, ctx):
    """Compartment-id whose mesh contains this MOOSE element, or None."""
    path = elem.path
    for cid, mesh in ctx.compartment.items():
        mp = mesh.path
        if path == mp or path.startswith(mp + '/'):
            return cid
    return None


def _spans_compartments(kind, name, target_comp, inputs, ctx):
    """True (and reported unsupported) if a Function reading ``inputs`` and
    writing ``target_comp`` would have to reach across compartments -- a MOOSE
    Function reads pools by index within one solver's scope, so a foreign read
    is out of bounds and would crash the multi-compartment solver."""
    comps = set(_elem_compartment(e, ctx) for e in inputs.order)
    comps.discard(None)
    if target_comp is not None:
        comps.add(target_comp)
    if len(comps) > 1:
        ctx.report.unsupported_add(
            f'{kind} for {name!r} spans compartments {sorted(comps)}; a MOOSE '
            'Function cannot read pools outside its own solver')
        ctx.unsupported_xcompt = True
        return True
    return False


def _inv(sid, ctx, substance_scale):
    """Factor relating a species' rate-law value to its MOOSE concentration:
    value = inv * conc. (Inverse of the value->conc scale.)"""
    info = ctx.species_info[sid]
    comp = info['comp']
    if info['substance_units']:            # value is an amount
        return ctx.comp_vol_m3[comp] / substance_scale
    size_scale = ctx.comp_vol_m3[comp] / ctx.comp_size[comp]  # m^3 per size unit
    return size_scale / substance_scale


def _si_massaction(result, reac, home_cid, ctx):
    """Convert value-space Kf/Kb to SI (mM-based) constants."""
    ss = ctx.subst_factor / units.AVOGADRO           # substance_scale (mol/unit)
    pref = ss / ctx.comp_vol_m3[home_cid]            # substance_scale / V_home[m^3]
    subs, prds, _ = participants(reac)
    kf = result['Kf_val'] * pref
    kb = result['Kb_val'] * pref
    for sid, st in subs:
        kf *= _inv(sid, ctx, ss) ** st
    for sid, st in prds:
        kb *= _inv(sid, ctx, ss) ** st
    for c in result.get('catalysts', set()):
        kf *= _inv(c, ctx, ss)
        kb *= _inv(c, ctx, ss)
    return kf, kb


def _si_mmenz(result, subs0, home_cid, ctx):
    """Convert value-space kcat/Km to SI (kcat 1/s, Km in mM)."""
    ss = ctx.subst_factor / units.AVOGADRO
    kcat = result['kcat_val'] * _inv(result['enzyme'], ctx, ss) * ss / ctx.comp_vol_m3[home_cid]
    km = result['Km_val'] / _inv(subs0, ctx, ss)
    return kcat, km


def _synthesize_enzyme(ctx, comp_sid):
    """A Michaelis-Menten rate law that lumps a constant, untracked enzyme
    concentration into its Vmax (V*S/(Km+S), no declared modifier -- see
    symbolic._michaelis_menten's docstring for why real curated SBML does
    this) still maps to a native MMenz: invent a BufPool held at the
    concentration that makes kcat*E reconstruct exactly the same Vmax, with
    the enzyme's *value-space* reading fixed at 1 by construction -- so
    _si_mmenz's existing kcat/Km conversion (which only depends on the
    enzyme's compartment and substance_units, never its stored value) needs
    no special-casing. Returns the new species id."""
    n = 0
    sid = '_impliedEnz0'
    while sid in ctx.species_info:
        n += 1
        sid = f'_impliedEnz{n}'
    ctx.species_info[sid] = {
        'comp': comp_sid,
        'substance_units': False,
        'boundary': True,
        'constant': True,
    }
    ss = ctx.subst_factor / units.AVOGADRO
    pool = _moose.BufPool(f'{ctx.compartment[comp_sid].path}/{sid}')
    pool.concInit = 1.0 / _inv(sid, ctx, ss)  # value-space reading == 1
    ctx.species[sid] = pool
    return sid


def _num_massaction(result, reac, ctx):
    """Number-space rate constants (numKf/numKb, units 1/s scaled by molecule
    counts) for a mass-action reaction. Unlike the concentration-space Kf/Kb,
    these do not reference any single compartment volume, so they are correct
    for a cross-compartment reaction whose substrates and products sit in
    different volumes -- and fixXreacs preserves numKf/numKb verbatim when it
    splits the reaction. Derivation: MOOSE flux [molecules/s] must equal the
    SBML extensive rate [substance/s] times subst_factor, giving
    numKf = Kf_val * subst_factor * prod_i f(species_i)^stoich_i, where the
    per-species factor f folds one power of subst_factor back out (and the
    SBML compartment size for concentration species)."""
    sf = ctx.subst_factor
    subs, prds, _ = participants(reac)

    def f(sid):
        info = ctx.species_info[sid]
        if info['substance_units']:          # rate law sees an amount
            return 1.0 / sf
        return 1.0 / (ctx.comp_size[info['comp']] * sf)  # ...sees a concentration

    numkf = result['Kf_val'] * sf
    for sid, st in subs:
        numkf *= f(sid) ** st
    numkb = result['Kb_val'] * sf
    for sid, st in prds:
        numkb *= f(sid) ** st
    # A catalyst enters both monomials once (M -> M + P), unconsumed.
    for c in result.get('catalysts', ()):
        fc = f(c)
        numkf *= fc
        numkb *= fc
    return numkf, numkb


def _wire(mreac, reac, ctx):
    """Connect substrate/product pools to a Reac/MMenz, honoring stoichiometry."""
    subs, prds, _ = participants(reac)
    for field, refs in (('sub', subs), ('prd', prds)):
        for sid, st in refs:
            pool = ctx.species.get(sid)
            if pool is not None:
                for _ in range(int(st)):
                    _moose.connect(mreac, field, pool, 'reac', 'OneToOne')


def _reac_id(reac, index):
    return reac.getIdAttribute() if reac.isSetIdAttribute() else f'reaction_{index}'


def _create_reactions(model, ctx):
    """Recognize mass-action / Michaelis-Menten kinetics numerically and emit
    native Reac / MMenz; everything else goes to the Function fallback."""
    variable_names = set(ctx.variable)
    fallback = []
    for r in range(model.getNumReactions()):
        reac = model.getReaction(r)
        if reac.getId() in ctx.skip_reactions:
            continue
        if reac.getFast():
            ctx.report.unsupported_add(f'fast reaction {reac.getId()!r} (no QSS handling)')
        home, home_cid = _reaction_home(reac, ctx)
        xcompt = len(_reac_compartments(reac, ctx)) > 1
        result = None
        if home is not None:
            result = identify(reac, ctx.const_param, ctx.comp_size, variable_names)
        # A cross-compartment reaction has to become a native Reac/MMenz: the
        # Function fallback reads pools by index within one solver's scope and
        # cannot span compartments (it would read out of bounds and crash).
        if xcompt and (result is None or result['kind'] != 'massaction'):
            ctx.report.unsupported_add(
                f'cross-compartment reaction {reac.getId()!r} is not native '
                'mass-action; no Function fallback across compartments')
            ctx.unsupported_xcompt = True
            continue
        if result is None:
            fallback.append(reac)
        elif result['kind'] == 'massaction':
            reac_id = _reac_id(reac, r)
            # A plain Reac (or, for an explicit-complex enzyme reconstructed
            # as two ordinary Reacs -- see writer.py's _emit_enz -- either
            # stage) is a group's own *direct* member on the write side, so
            # its SBML id resolves straight through member_parent_path;
            # MMenz/Enz below are instead parented under their enzyme pool,
            # which already carries the right placement transitively.
            parent_path = ctx.member_parent_path.get(reac_id, home.path)
            mr = _moose.Reac(f'{parent_path}/{reac_id}')
            if xcompt:
                # Volume-independent number-space constants; fixXreacs preserves
                # numKf/numKb when it splits the reaction across the junction.
                mr.numKf, mr.numKb = _num_massaction(result, reac, ctx)
            else:
                mr.Kf, mr.Kb = _si_massaction(result, reac, home_cid, ctx)
            _wire(mr, reac, ctx)
            # A catalyst (modifier that enters the rate multiplicatively) is
            # wired as substrate AND product so it drives the rate without
            # being consumed.
            for cat in result.get('catalysts', ()):
                pool = ctx.species.get(cat)
                if pool is not None:
                    _moose.connect(mr, 'sub', pool, 'reac', 'OneToOne')
                    _moose.connect(mr, 'prd', pool, 'reac', 'OneToOne')
            _apply_layout_annotation(reac, mr.path)
            ctx.report.reactions_native += 1
        elif result['kind'] == 'mmenz':
            if result['enzyme'] is None:
                # Lumped-Vmax law, no declared modifier (see
                # symbolic._michaelis_menten) -- still native, with an
                # invented constant-concentration enzyme pool standing in
                # for the untracked one the SBML file folded into Vmax.
                result['enzyme'] = _synthesize_enzyme(ctx, home_cid)
            if result['enzyme'] in ctx.species:
                enzpool = ctx.species[result['enzyme']]
                mm = _moose.MMenz(f'{enzpool.path}/{_reac_id(reac, r)}')
                mm.kcat, mm.Km = _si_mmenz(result, reac.getReactant(0).getSpecies(),
                                           home_cid, ctx)
                _moose.connect(enzpool, 'nOut', mm, 'enzDest')
                _wire(mm, reac, ctx)
                _apply_layout_annotation(reac, mm.path)
                ctx.report.reactions_native += 1
            else:
                fallback.append(reac)
        else:
            fallback.append(reac)
    _build_fallback_functions(fallback, ctx)


def _build_fallback_functions(reactions, ctx):
    """General-ODE assembly for reactions with non-native rate laws: per
    reacting species build one Function giving dn/dt = subst_factor *
    Sum_j netstoich_ij * KL_j."""
    contrib = {}  # sid -> list of (netstoich, reaction)
    for reac in reactions:
        subs, prds, _ = participants(reac)
        net = {}
        for sid, st in subs:
            net[sid] = net.get(sid, 0.0) - st
        for sid, st in prds:
            net[sid] = net.get(sid, 0.0) + st
        for sid, ns in net.items():
            if ns == 0.0:
                continue
            info = ctx.species_info.get(sid)
            if info is None or info['boundary'] or info['constant']:
                continue  # not altered by reactions
            contrib.setdefault(sid, []).append((ns, reac))

    for sid, terms in contrib.items():
        inputs = _Inputs(ctx)
        resolve = _resolver(inputs)
        try:
            pieces = []
            for ns, reac in terms:
                kl = reac.getKineticLaw()
                if kl is None or kl.getMath() is None:
                    raise UnsupportedMath(f'reaction {reac.getId()!r} has no kinetic law')
                pieces.append(f'{ns!r}*({to_exprtk(kl.getMath(), resolve)})')
        except UnsupportedMath as e:
            ctx.report.unsupported_add(
                f'species {sid!r} derivative not built: {e}')
            continue
        if _spans_compartments('derivative', sid, ctx.species_info[sid]['comp'],
                               inputs, ctx):
            continue
        expr = f'{ctx.subst_factor!r}*({" + ".join(pieces)})'
        pool = ctx.species[sid]
        fn = _make_function(f'{pool.path}/dot', expr, inputs)
        _moose.connect(fn, 'valueOut', pool, 'increment')
        # fn is a new object with no annotation of its own; borrow the
        # position of whichever contributing reaction it was built from
        # (first one, arbitrarily, if several) so it doesn't default to (0, 0).
        _apply_layout_annotation(terms[0][1], fn.path)
        ctx.report.reactions_function += 1


def _wire_enz_subprd(enz_elem, subs, prds, ctx):
    """Like _wire, but takes pre-filtered (species_id, stoichiometry) lists
    (the enzyme and complex already excluded) rather than re-deriving them
    from the reaction, since an enz pair's substrates/products come from
    two different reactions (formation/catalysis) with the enzyme and
    complex species filtered out of each -- see _create_enz_pairs."""
    for field, refs in (('sub', subs), ('prd', prds)):
        for sid, st in refs:
            pool = ctx.species.get(sid)
            if pool is not None:
                for _ in range(int(st)):
                    _moose.connect(enz_elem, field, pool, 'reac', 'OneToOne')


def _enz_base_name(reac):
    """Recovers the original moose Enz element's own name from the
    formation reaction's SBML name (e.g. 'CaM_act_305 complex formation'
    -> 'CaM_act_305') -- see writer.py's _emit_enz, which derives both the
    formation/catalysis reactions' names from it. Falls back to the
    reaction's own id (through the usual SBML-id sanitization/dedup) if no
    name was set."""
    name = reac.getName()
    suffix = ' complex formation'
    if name and name.endswith(suffix):
        return name[:-len(suffix)]
    return reac.getId()


def _create_enz_pairs(model, ctx):
    """Reassembles each formation/catalysis pair _identify_enz_pairs found
    into a real moose Enz (+ its complex pool, nested under it exactly like
    a live-built one -- see moose_graph.is_enz_complex's own structural
    check), instead of the two independent Reacs the generic 'massaction'
    path would otherwise produce for them."""
    for pair in ctx.enz_pairs:
        formation, catalysis = pair['formation'], pair['catalysis']
        enz_sid, cplx_sid = pair['enzyme'], pair['cplx']
        enzpool = ctx.species.get(enz_sid)
        if enzpool is None:
            ctx.report.unsupported_add(
                f'enz pair {formation.getId()!r}/{catalysis.getId()!r}: '
                f'enzyme species {enz_sid!r} not found; left unreconstructed')
            continue

        if formation.getKineticLaw() is None or catalysis.getKineticLaw() is None:
            ctx.report.unsupported_add(
                f'enz pair {formation.getId()!r}/{catalysis.getId()!r}: missing kinetic law')
            continue

        # normalize()'s own promoteLocalParameters step (run once, early in
        # read()) has already renamed each local parameter to
        # '{reaction_id}_{param_id}' on the model's global parameter list
        # by the time this runs -- see ctx.const_param, built by
        # _create_parameters from exactly that list.
        def _promoted_param(reac, pid):
            return ctx.const_param.get(f'{reac.getId()}_{pid}')

        k1_raw = _promoted_param(formation, 'k1')
        k3_raw = _promoted_param(catalysis, 'k3')
        if k1_raw is None or k3_raw is None:
            ctx.report.unsupported_add(
                f'enz pair {formation.getId()!r}/{catalysis.getId()!r}: missing k1/k3 parameter')
            continue
        k2_raw = _promoted_param(formation, 'k2') if formation.getReversible() else 0.0

        f_subs, _, _ = participants(formation)
        _, c_prds, _ = participants(catalysis)
        subs = [(sid, st) for sid, st in f_subs if sid != enz_sid]
        prds = [(sid, st) for sid, st in c_prds if sid != enz_sid]

        # Inverts writer.py's e.k1 * AVOGADRO**(order_sub-1) scaling (k2/k3
        # are plain, unscaled first-order rate constants). Always enzyme +
        # substrates, regardless of whether E is a modifier or reactant --
        # the rate law itself (k1*E*S...) always multiplies by E's own
        # amount either way; see writer.py's matching comment on
        # _emit_enz's own order_sub.
        order_sub = 1 + sum(int(st) for _, st in subs)
        k1 = k1_raw / (units.AVOGADRO ** (order_sub - 1))

        enz_elem = _moose.Enz(f'{enzpool.path}/{_enz_base_name(formation)}')
        # Enz (unlike MMenz, which pairs nOut/enzDest) has its own uniform
        # sub/prd/enz/cplx SharedFinfo pattern -- the enzyme and complex
        # pools both connect through the generic pool-side 'reac' field,
        # exactly like _wire_enz_subprd's sub/prd connections below
        # (verified directly against Enz's own getFieldNames('sharedFinfo')).
        _moose.connect(enz_elem, 'enz', enzpool, 'reac', 'OneToOne')

        cplx_sp = model.getSpecies(cplx_sid)
        cplx_pool = _moose.Pool(f'{enz_elem.path}/{cplx_sid}')
        if cplx_sp is not None:
            comp_sid = cplx_sp.getCompartment()
            cplx_pool.nInit = units.species_ninit(
                cplx_sp, model.getCompartment(comp_sid), ctx.subst_factor)
            _apply_layout_annotation(cplx_sp, cplx_pool.path)
            ctx.species_info[cplx_sid] = {
                'comp': comp_sid,
                'substance_units': cplx_sp.getHasOnlySubstanceUnits(),
                'boundary': cplx_sp.getBoundaryCondition(),
                'constant': cplx_sp.getConstant(),
            }
        ctx.species[cplx_sid] = cplx_pool
        _moose.connect(enz_elem, 'cplx', cplx_pool, 'reac', 'OneToOne')

        _wire_enz_subprd(enz_elem, subs, prds, ctx)
        # k1/k2/k3 set only after every sub/prd/enz/cplx connection exists:
        # Enz resolves its own enclosing mesh (and hence the volume its
        # k1<->concK1 conversion uses) off those connections, so assigning
        # k1 any earlier -- before the enzyme/complex/substrate pools are
        # wired up -- silently computes it against the wrong (apparently
        # unit, pre-resolution) volume (verified directly: assigning before
        # wiring reads back off by exactly one factor of AVOGADRO*volume).
        # k3 and k2 are also set before k1 regardless, since k1's own setter
        # is the one that depends on k2/k3 already being final.
        enz_elem.k3 = k3_raw
        enz_elem.k2 = k2_raw
        enz_elem.k1 = k1
        _apply_layout_annotation(formation, enz_elem.path)
        ctx.report.reactions_native += 1


def _create_rules(model, ctx):
    for r in range(model.getNumRules()):
        rule = model.getRule(r)
        if rule.isAlgebraic():
            ctx.report.unsupported_add('algebraic rule (no DAE solver in MOOSE)')
            continue
        var = rule.getVariable()
        math = rule.getMath()
        if math is None:
            continue

        target, scale, _is_species = _rule_target(var, ctx)
        if target is None:
            ctx.report.unsupported_add(f'rule target {var!r} not found')
            continue

        inputs = _Inputs(ctx)
        try:
            body = to_exprtk(math, _resolver(inputs))
        except UnsupportedMath as e:
            ctx.report.unsupported_add(f'rule for {var!r}: {e}')
            continue
        if _spans_compartments('rule', var, _elem_compartment(target, ctx),
                               inputs, ctx):
            continue

        if rule.isAssignment():
            # A 'kind' annotation (writer.py's own _create_rules) marks an
            # assignment rule that came from kkit's own setConc/
            # setConcInit convention (sum/general/stim), rather than a
            # plain SBML one (e.g. from BioModels) -- those always
            # reconnect via setN instead, unchanged below. kkit's
            # convention needs a different installed expr, not just a
            # different dest field: Stoich's own internal
            # target.N = fn_result*NA*target.volume multiply for a
            # setConc/setConcInit target (confirmed directly, see
            # writer.py's own matching comment) means the N value this
            # app would otherwise install directly (scale*body, exactly
            # as the plain setN case below) needs dividing by that same
            # NA*target.volume first, so Stoich's own multiply lands back
            # on it. body itself is "the total amount this rule computes"
            # as a single semantic value regardless of its own internal
            # shape (sum of inputs, a general expr with its own additive
            # constant, or a pure function of t with no species reference
            # at all) -- scaling it as one whole quantity (rather than
            # trying to rescale its individual x-tokens, which was tried
            # and rejected: it only happens to cancel correctly for a
            # pure sum, since any other term, like a general function's
            # own additive constant, picks up writer.py's own outer
            # *target.volume wrap -- needed there for the written SBML
            # math to validly compute the species' own amount -- without
            # a matching per-token factor to cancel it back out) is what
            # keeps this correct for every shape alike. The one accepted
            # trade-off: the installed text is this net_scale*(...) form,
            # not kkit-web's own simple x0+x1+.../x0*2+1 shape, so a
            # native-SBML-reloaded sum can show as a general function
            # (describe_stim's own shape-based classifier doesn't
            # recognize this nested form as "x0+x1+..."), and a general
            # function's own Properties-panel expr looks unlike what the
            # user originally typed -- cosmetic/display-only, not a
            # simulation-correctness issue (every value here is verified
            # numerically exact, see this plan's own round-trip tests).
            kind = (_read_layout_annotation(rule).get('kind')
                    if _is_species and target.isA['PoolBase'] else None)
            if kind is not None:
                dest_field = 'setConcInit' if target.isA['BufPool'] else 'setConc'
                net_scale = scale / (units.AVOGADRO * target.volume)
                expr = body if net_scale == 1.0 else f'{net_scale!r}*({body})'
            else:
                dest_field = 'setN'
                expr = body if scale == 1.0 else f'{scale!r}*({body})'
            fn = _make_function(f'{target.path}/assign', expr, inputs)
            _moose.connect(fn, 'valueOut', target, dest_field)
            _apply_layout_annotation(rule, fn.path)
            ctx.report.assignment_rules += 1
        elif rule.isRate():
            expr = body if scale == 1.0 else f'{scale!r}*({body})'
            fn = _make_function(f'{target.path}/rate', expr, inputs)
            _moose.connect(fn, 'valueOut', target, 'increment')
            _apply_layout_annotation(rule, fn.path)
            ctx.report.rate_rules += 1


def _rule_target(var, ctx):
    """Resolve a rule variable to (moose element, n-scale factor, is_species).
    The scale converts an SBML value/derivative into MOOSE number units."""
    if var in ctx.species:
        info = ctx.species_info[var]
        scale = ctx.subst_factor
        if not info['substance_units']:
            scale = ctx.subst_factor * ctx.comp_size[info['comp']]
        return ctx.species[var], scale, True
    if var in ctx.variable:
        return ctx.variable[var], 1.0, False
    return None, 1.0, False


def _detect_unsupported(model, ctx):
    if model.getNumEvents() > 0:
        ctx.report.unsupported_add(
            f'{model.getNumEvents()} event(s): MOOSE has no discrete-event support')


def _position_compartments(compts):
    """Chain compartments along x so successive CubeMeshes abut (shifting both
    x0 and x1 preserves each width, hence each volume). Adjacent meshes are
    what buildMeshJunctions needs to couple diffusion. Mirrors
    moose.chemUtil.add_Delete_ChemicalSolver.positionCompt."""
    for i in range(len(compts) - 1):
        compts[i + 1].x1 += compts[i].x1
        compts[i + 1].x0 += compts[i].x1


def _setup_solver(ctx, solver):
    """Add one Ksolve(+Dsolve)+Stoich per compartment. For multi-compartment
    models the cross-compartment reactions are first split by fixXreacs into
    per-compartment halves that talk to local proxy pools; the two solvers then
    exchange those proxies (Ksolve<->Ksolve), and a Dsolve mesh junction couples
    any diffusing pools. See moose-examples/crossComptSimpleReac and
    moose.chemUtil setCompartmentSolver."""
    if solver == 'ee':
        return
    compts = list(ctx.compartment.values())
    multi = len(compts) > 1
    if multi:
        # A non-native cross-compartment coupling would leave a hole in the ODEs
        # (no Function can cross compartments), so refuse to build a solver that
        # would silently simulate the wrong system.
        if ctx.unsupported_xcompt:
            ctx.report.unsupported_add(
                'solver not built: model has cross-compartment coupling that '
                'is not native mass-action')
            return
        from moose.fixXreacs import fixXreacs
        compts = sorted(compts, key=lambda c: c.volume)  # smallest first
        _position_compartments(compts)
        fixXreacs(ctx.root.path)

    for comp in compts:
        if solver == 'gssa':
            ksolve = _moose.Gsolve(f'{comp.path}/ksolve')
            # GSSA is event-driven: a Function's contribution (rate/assignment
            # rule, or the non-native fallback ODE) has no reaction event of
            # its own to trigger a re-check, so it would go stale between
            # unrelated events unless polled on a clock (see
            # moose-examples/snippets/funcInputToPools.py). Skip the cost when
            # this compartment has no Function to poll.
            if _moose.wildcardFind(comp.path + '/##[ISA=Function]'):
                ksolve.useClockedUpdate = True
        else:
            ksolve = _moose.Ksolve(f'{comp.path}/ksolve')
            # Many BioModels are stiff; LSODA (like RoadRunner's CVODE) handles
            # them where the default explicit RKF45 diverges. Only for a single
            # compartment though: LSODA does not integrate the cross-compartment
            # proxy exchange that couples a multi-compartment model.
            if not multi:
                try:
                    ksolve.method = 'lsoda'
                except Exception:
                    pass
        dsolve = _moose.Dsolve(f'{comp.path}/dsolve') if multi else None
        stoich = _moose.Stoich(f'{comp.path}/stoich')
        stoich.ksolve = ksolve
        if dsolve is not None:
            stoich.dsolve = dsolve
        stoich.compartment = comp
        stoich.reacSystemPath = comp.path + '/##'  # last: this triggers the build
        # NOTE: a Function wired x[i]<-nOut-<pool and valueOut->pool's
        # increment/setN (see _make_function) needs no useClock of its own:
        # Stoich's compile step above recognizes that exact wiring within its
        # path and absorbs the Function into an internal FuncTerm it drives
        # directly, independent of the Function's own (now -2/unscheduled)
        # Clock tick. Confirmed by direct test against ReadKkit.cpp's
        # buildSumTotal, which uses the identical wiring with no useClock.

    if multi:
        # Couple diffusion across each adjacent (volume-sorted) mesh pair. Pure
        # reaction transport already works through the Ksolve proxy exchange, so
        # a junction that finds no shared voxels is harmless -- guard it anyway.
        dsolves = [_moose.element(c.path + '/dsolve') for c in compts]
        for i in range(len(dsolves) - 1):
            try:
                dsolves[i + 1].buildMeshJunctions(dsolves[i])
            except Exception as e:
                ctx.report.warnings.append(
                    f'mesh junction {compts[i].name}<->{compts[i + 1].name} failed: {e}')


# ----------------------------------------------------------------------
# public entry point
# ----------------------------------------------------------------------
_NAME_RE = re.compile(r'[^A-Za-z0-9_]+')


def _default_model_name(model, filepath):
    """A moose-legal name for ``model``, for the default loadpath: its SBML
    id if set (already SId-constrained -- letters/digits/underscore, not
    starting with a digit -- so safe to use as-is), else its human-readable
    name (sanitized), else the source filename's basename (sanitized)."""
    name = model.getId() if model.isSetId() else ''
    if name:
        return name
    name = model.getName() if model.isSetName() else ''
    if not name:
        name = os.path.splitext(os.path.basename(filepath))[0]
    name = _NAME_RE.sub('_', name).strip('_')
    if not name:
        name = 'model'
    if name[0].isdigit():
        name = '_' + name
    return name


def read(filepath, loadpath=None, solver='gsl', validate=True):
    """Load ``filepath`` (an SBML document) into a new MOOSE subtree rooted
    at ``loadpath``.

    ``loadpath`` defaults to ``/library/{model_name}``, where ``model_name``
    is taken from the SBML model's ``id`` (or, failing that, its ``name``,
    or the source filename) -- see :func:`_default_model_name`.

    ``solver`` selects the chemical solver built over the result: ``'gsl'``
    (default) for deterministic ODE integration via Ksolve, ``'gssa'`` for
    the stochastic Gillespie solver via Gsolve, or ``'ee'`` to skip solver
    setup entirely (the caller is responsible for scheduling). ``validate``
    controls whether libsbml errors on the document abort the load
    (:class:`SBMLValidationError`) or are ignored.

    Returns ``(element, report)``: the loaded root element, and a
    :class:`~.report.LoadReport` recording what could not be represented
    faithfully -- see the package docstring for the overall design and its
    hard limits.
    """
    if not os.path.isfile(filepath):
        raise FileNotFoundError(f'No such file: {filepath}')
    doc = libsbml.readSBML(filepath)
    if doc is None:
        raise ModelLoadError('Empty SBML doc', filepath, loadpath)
    if validate and doc.getNumErrors(libsbml.LIBSBML_SEV_ERROR) > 0:
        errs = [doc.getError(i).getMessage()
                for i in range(doc.getNumErrors())
                if doc.getError(i).getSeverity() >= libsbml.LIBSBML_SEV_ERROR]
        raise SBMLValidationError('\n'.join(errs))

    if loadpath is None:
        peek = doc.getModel()
        if peek is None:
            raise ModelLoadError('Invalid SBML: no model element', filepath, loadpath)
        loadpath = f'/library/{_default_model_name(peek, filepath)}'
        if not _moose.exists('/library'):
            _moose.Neutral('/library')

    report = LoadReport(filepath=filepath, loadpath=loadpath)
    report.normalized, skipped = normalize(doc)
    report.warnings += skipped

    model = doc.getModel()
    if model is None:
        raise ModelLoadError('Invalid SBML: no model element', filepath, loadpath)
    if model.getNumCompartments() == 0:
        raise ModelLoadError('Model has no compartments', filepath, loadpath)

    root = _moose.Neutral(loadpath)
    ctx = _Context(root, report)
    # SI: n = (SBML amount) * NA * substance_scale, volumes in m^3 (units.py).
    ctx.subst_factor = units.AVOGADRO * units.substance_scale(model)

    _classify_rules(model, ctx)
    _create_compartments(model, ctx)
    _read_groups(model, ctx)
    _identify_enz_pairs(model, ctx)
    _create_species(model, ctx)
    _create_parameters(model, ctx)
    _create_enz_pairs(model, ctx)
    _read_diffusion(model, ctx)
    _create_reactions(model, ctx)
    _create_rules(model, ctx)
    _detect_unsupported(model, ctx)
    _setup_solver(ctx, solver)

    element = _moose.element(loadpath)
    print(f"Loaded SBML model '{filepath}' into '{element.path}'")
    return element, report
