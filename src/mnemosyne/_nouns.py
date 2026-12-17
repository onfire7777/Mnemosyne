"""English noun inflections shared by episodic extraction and ledger questions."""

_PLURAL_CHE_E_NOUNS = frozenset((
    "avalanches backaches caches cliches earaches headaches niches psyches stomachaches "
    "toothaches "
).split())
_PLURAL_S_EXCEPTIONS = frozenset((
    "aliases atlases biases bonuses buses campuses canvases censuses choruses circuses "
    "consensuses corpuses focuses gases geniuses irises lenses minibuses nexuses omnibuses "
    "pluses statuses syllabuses terminuses viruses "
).split())
_PLURAL_ACRONYM_IS_NOUNS = frozenset((
    "apis clis cpus crds dbs gpus guis ids ips jwts kpis orms prs sdks slas slos uis uris urls "
    "vms "
).split())
_SINGULAR_AS_NOUNS = frozenset((
    "alias atlas bias canvas christmas gas pancreas "
).split())
_IRREGULAR_PLURAL_SINGULARS = {
    "analyses": "analysis",
    "theses": "thesis",
    "crises": "crisis",
    "hypotheses": "hypothesis",
    "syntheses": "synthesis",
    "diagnoses": "diagnosis",
    "synopses": "synopsis",
    "parentheses": "parenthesis",
    "ellipses": "ellipsis",
    "oases": "oasis",
    "emphases": "emphasis",
    "geneses": "genesis",
    "indices": "index",
    "matrices": "matrix",
    "vertices": "vertex",
    "appendices": "appendix",
    "codices": "codex",
    "vortices": "vortex",
    "helices": "helix",
    "quizzes": "quiz",
    "fezzes": "fez",
    "whizzes": "whiz",
    "phenomena": "phenomenon",
    "criteria": "criterion",
    "automata": "automaton",
    "memoranda": "memorandum",
    "spectra": "spectrum",
    "strata": "stratum",
    "addenda": "addendum",
    "errata": "erratum",
    "curricula": "curriculum",
    "stimuli": "stimulus",
    "radii": "radius",
    "foci": "focus",
    "nuclei": "nucleus",
    "fungi": "fungus",
    "cacti": "cactus",
    "alumni": "alumnus",
    "syllabi": "syllabus",
    "termini": "terminus",
    "antennae": "antenna",
    "formulae": "formula",
    "nebulae": "nebula",
    "vertebrae": "vertebra",
    "larvae": "larva",
}
_ALT_PLURAL_SINGULARS = {
    "bases": ("basis", "base"),
    "axes": ("axis", "axe", "ax"),
}


def singular_noun(token: str) -> str:
    raw = token.strip()
    if len(raw) >= 3 and raw.endswith("s") and raw[:-1].isupper():
        return raw[:-1].lower()
    if len(raw) >= 4 and raw.endswith("es") and raw[:-2].isupper():
        return raw[:-2].lower()
    w = raw.lower()
    if w in _PLURAL_ACRONYM_IS_NOUNS:
        return w[:-1]
    if w in _IRREGULAR_PLURAL_SINGULARS:
        return _IRREGULAR_PLURAL_SINGULARS[w]
    if w in _ALT_PLURAL_SINGULARS:
        return _ALT_PLURAL_SINGULARS[w][0]
    if len(w) <= 3 or w in _SINGULAR_AS_NOUNS:
        return w
    if w in _PLURAL_S_EXCEPTIONS:
        return w[:-2]
    if w in _PLURAL_CHE_E_NOUNS:
        return w[:-1]
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith(("ches", "shes", "sses", "xes", "zes")) and len(w) > 4:
        return w[:-2]
    if w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w
