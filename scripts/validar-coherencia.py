#!/usr/bin/env python3
"""Comprueba que cada workload es coherente entre sus dos ficheros.

El alta de un workload es copiar-pegar-sustituir en
`overlays/prod/projects/<x>.yaml` y `overlays/prod/apps/<x>.yaml`. El error
probable de ese procedimiento es un nombre sin sustituir: un namespace, un repo
o un `project` que no casan entre los dos ficheros. Argo CD lo detecta —rechaza el sync— pero lo detecta en el clúster,
después del merge, con el workload ya dado de alta y sin desplegar.

Esto lo detecta en el PR, que es donde cuesta un minuto arreglarlo.

Con el tiempo ha crecido más allá de "los dos ficheros casan": también vigila
las invariantes del motor (sin finalizer, sin poda, waves), la política de
revisiones (`targetRevision`) y el endurecimiento mínimo de `values.yaml`. La
lista completa de reglas está en `docs/aislamiento-multi-workload.md §6`
("Reglas de validar-coherencia.py"), el porqué de cada una en su docstring o
comentario, y cada regla tiene su test en
`tests/test_validar_coherencia.py`.

    Uso:  python3 scripts/validar-coherencia.py
    Sale con código 1 si hay alguna incoherencia.

    VALIDAR_COHERENCIA_RAIZ=<dir>  valida otro árbol con la misma forma. Lo
    usan los tests para ejercitar cada regla sobre un fixture mínimo sin tocar
    el repo real.
"""

from __future__ import annotations

import os
import pathlib
import re
import sys

try:
    import yaml
except ImportError:  # pragma: no cover
    sys.exit("Falta PyYAML:  pip install pyyaml")

RAIZ = pathlib.Path(
    os.environ.get("VALIDAR_COHERENCIA_RAIZ")
    or pathlib.Path(__file__).resolve().parent.parent
).resolve()
DIR_PROYECTOS = RAIZ / "overlays" / "prod" / "projects"
DIR_APPS = RAIZ / "overlays" / "prod" / "apps"
DIR_SEEDS = RAIZ / "lab" / "workload" / "seeds"
INSTALL_SH = RAIZ / "scripts" / "install.sh"
APP_MOTOR = RAIZ / "overlays" / "prod" / "argo-cd.yaml"
ROOT_APP = RAIZ / "bootstrap" / "root-app.yaml"
VALORES_MOTOR = RAIZ / "config" / "argo-cd" / "values.yaml"
SERVIDOR_ESPERADO = "https://kubernetes.default.svc"

# Wave por kind. Es lo que ordena el arranque: el motor antes que las
# fronteras, y las fronteras antes que lo que confinan. Una Application cuyo
# AppProject aún no existe queda en error permanente; un AppProject antes que
# el motor que lo interpreta no tiene sentido.
WAVE_MOTOR = "-2"
WAVE_PROYECTOS = "0"
WAVE_APPS = "1"

# Componentes del motor que deben declarar requests y limits. Sin requests el
# scheduler no reserva nada y el controller compite a ciegas con los workloads
# que gestiona; sin limits, un render patológico en el repo-server (un chart
# enorme, un kustomize recursivo) puede comerse la memoria del nodo.
COMPONENTES_CON_RECURSOS = ("controller", "repoServer", "server", "redis",
                            "applicationSet", "dex")

# --- Política de revisiones (targetRevision) -------------------------------
# La decisión y su porqué están en docs/aislamiento-multi-workload.md §5. En
# corto:
#
#   - Repos PROPIOS (misma organización que el repo de plataforma): `main` o
#     una revisión fija. `main` es aceptable porque esa rama está protegida
#     —PR obligatorio— y la CI del workload commitea ahí su tag de imagen: es
#     "desplegar al mergear", y el commit es el registro.
#   - Repos AJENOS: solo revisión fija (tag semver o SHA completo). Su `main`
#     no lo protege nadie de esta organización, y seguirlo es dejar que un
#     tercero despliegue en este clúster sin PR.
#   - Charts: versión exacta. Un rango (`^1.2`, `1.*`) hace que el mismo commit
#     de este repo despliegue cosas distintas según el día.
#
# Nunca `HEAD`, nunca vacío (Argo CD lo interpreta como HEAD), nunca `*`, y
# nunca otra rama: una rama de feature no está protegida y es exactamente el
# tipo de referencia que alguien olvida apuntando a producción.
RAMA_PROTEGIDA = "main"
RX_TAG_SEMVER = re.compile(r"^v?\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
RX_SHA = re.compile(r"^[0-9a-f]{40}$")
RX_VERSION_CHART = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")

# Los arquetipos válidos NO se listan aquí: son los que el laboratorio sabe
# sembrar. Derivarlos del directorio evita que la lista y las semillas
# diverjan, que es el fallo que dejaría a `levantar.sh` cayendo al arquetipo
# por defecto en silencio.
ARQUETIPOS = frozenset(
    d.name for d in DIR_SEEDS.iterdir() if d.is_dir()
) if DIR_SEEDS.is_dir() else frozenset()

# Marcadores de `plantillas/`. Si alguno llega a overlays/, el alta se quedó a
# medias: el fichero es sintácticamente válido y Argo CD crearía un AppProject
# llamado literalmente NOMBRE.
MARCADORES = ("NOMBRE", "REPO_URL", "DESCRIPCION", "GRUPO", "ARQUETIPO",
              "REVISION", "CAMBIAME")

# Proyectos que no describen un workload y por tanto no tienen Application
# homónima en overlays/prod/apps.
PROYECTOS_DE_PLATAFORMA = {"platform"}

errores: list[str] = []


def error(msg: str) -> None:
    errores.append(msg)


def cargar(ruta: pathlib.Path) -> dict:
    with ruta.open(encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def recursos_de(kustomization: pathlib.Path) -> set[str]:
    return set(cargar(kustomization).get("resources", []))


def ficheros_yaml(directorio: pathlib.Path) -> list[pathlib.Path]:
    return sorted(
        p for p in directorio.glob("*.yaml") if p.name != "kustomization.yaml"
    )


def fuentes_de(spec: dict) -> list[dict]:
    """Las fuentes de una Application, venga en `source` o en `sources`."""
    if spec.get("sources"):
        return [f for f in spec["sources"] if isinstance(f, dict)]
    if spec.get("source"):
        return [spec["source"]]
    return []


def escalares(nodo) -> "list[str]":
    """Todas las cadenas de un documento YAML, a cualquier profundidad."""
    if isinstance(nodo, str):
        return [nodo]
    if isinstance(nodo, dict):
        return [s for k, v in nodo.items() for s in escalares(k) + escalares(v)]
    if isinstance(nodo, list):
        return [s for v in nodo for s in escalares(v)]
    return []


def comprobar_marcadores_de_plantilla() -> None:
    """Ningún marcador de `plantillas/` puede sobrevivir en `overlays/`.

    `alta-workload.py` los sustituye todos, pero el alta también se puede hacer
    a mano copiando la plantilla, y ahí se olvida uno. El resultado es YAML
    válido —Argo CD crearía un AppProject llamado literalmente `NOMBRE`— así
    que ni el parser ni Kustomize lo detectan.

    Se mira el VALOR, no el texto del fichero: los comentarios de estos
    manifiestos están en castellano y llenos de mayúsculas, y buscar sobre el
    texto convierte cualquier frase enfática en un falso positivo.
    """
    for directorio in (DIR_PROYECTOS, DIR_APPS):
        for ruta in ficheros_yaml(directorio):
            for valor in escalares(cargar(ruta)):
                for marcador in MARCADORES:
                    if re.search(rf"(?<![\w-]){marcador}(?![\w-])", valor):
                        error(f"{ruta.relative_to(RAIZ)}: queda el marcador "
                              f"{marcador!r} de plantillas/ en el valor "
                              f"{valor!r}. El alta está a medias.")


def comprobar_version_del_chart() -> None:
    """La versión del chart está escrita en dos sitios y deben coincidir.

    `install.sh` la usa para el `helm template` del arranque; `argo-cd.yaml`
    para el régimen estacionario. Si divergen, el clúster nace con una versión
    de Argo CD y Argo CD se reinstala a sí mismo con otra en cuanto sincroniza
    —sin que nadie lo pida y sin que el diff del PR lo enseñe.
    """
    m = re.search(r'^CHART_VERSION="([^"]+)"', INSTALL_SH.read_text(encoding="utf-8"),
                  re.MULTILINE)
    if not m:
        error(f"{INSTALL_SH.relative_to(RAIZ)}: no se encuentra CHART_VERSION")
        return
    version_script = m.group(1)

    fuentes = (cargar(APP_MOTOR).get("spec", {}) or {}).get("sources", []) or []
    chart = next((s for s in fuentes if s.get("chart") == "argo-cd"), None)
    if chart is None:
        error(f"{APP_MOTOR.relative_to(RAIZ)}: no hay ninguna source con "
              f"chart 'argo-cd'")
        return
    version_app = chart.get("targetRevision")

    if version_script != version_app:
        error(f"versión del chart argo-cd divergente: install.sh dice "
              f"{version_script!r} y {APP_MOTOR.relative_to(RAIZ)} dice "
              f"{version_app!r}. El clúster arrancaría con una versión y se "
              f"reinstalaría con otra en el primer sync.")


def comprobar_repo_de_plataforma() -> None:
    """`install.sh` crea la credencial del repo que lee la root-app.

    Si esas dos URLs divergen, el bootstrap instala una credencial para un repo
    y la root-app intenta clonar otro: queda en `failed to list refs` con
    `health: Healthy`, que es el fallo que peor se ve.
    """
    m = re.search(r'^PLATFORM_REPO="([^"]+)"', INSTALL_SH.read_text(encoding="utf-8"),
                  re.MULTILINE)
    if not m:
        error(f"{INSTALL_SH.relative_to(RAIZ)}: no se encuentra PLATFORM_REPO")
        return

    root_app = RAIZ / "bootstrap" / "root-app.yaml"
    url_root = ((cargar(root_app).get("spec") or {}).get("source") or {}).get("repoURL")

    if m.group(1) != url_root:
        error(f"PLATFORM_REPO de install.sh ({m.group(1)!r}) no coincide con el "
              f"repoURL de {root_app.relative_to(RAIZ)} ({url_root!r}). El "
              f"bootstrap crearía la credencial de un repo distinto del que "
              f"lee la root-app.")

    # La fuente `$values` del motor tiene que ser ESTE repo. Si apuntase a
    # otro, Argo CD se reinstalaría con unos valores que nadie revisa en este
    # PR, y el bootstrap (que lee config/argo-cd/values.yaml en local) y el
    # régimen estacionario dejarían de ver el mismo fichero.
    fuentes = (cargar(APP_MOTOR).get("spec") or {}).get("sources") or []
    for f in fuentes:
        if isinstance(f, dict) and f.get("ref") == "values" \
                and f.get("repoURL") != url_root:
            error(f"{APP_MOTOR.relative_to(RAIZ)}: la fuente `ref: values` lee "
                  f"{f.get('repoURL')!r}, pero el repo de plataforma es "
                  f"{url_root!r}. Ponle el mismo repoURL que la root-app.")


# ---------------------------------------------------------------------------
# Política de revisiones
# ---------------------------------------------------------------------------

def repo_de_plataforma() -> "str | None":
    """repoURL de la root-app: el repo que define qué es "propio"."""
    if not ROOT_APP.is_file():
        return None
    return ((cargar(ROOT_APP).get("spec") or {}).get("source") or {}).get("repoURL")


def organizacion(url: "str | None") -> str:
    """Prefijo de organización/grupo de una URL de repo, con `/` final.

    `https://forja/org/repo.git` -> `https://forja/org/`. Con grupos anidados
    (GitLab) es el grupo padre inmediato, que es el que comparte la protección
    de rama. Se deriva de la root-app y no se escribe a fuego para que el
    laboratorio, que reescribe todas las URLs a su Gitea, siga validando con
    la misma regla.
    """
    if not url:
        return "\0"  # no casa con nada: sin root-app no hay repos "propios"
    return url.rstrip("/").rsplit("/", 1)[0] + "/"


def problema_de_revision(fuente: dict, org_plataforma: str) -> "str | None":
    """Devuelve por qué `targetRevision` de esta fuente incumple la política.

    `None` si la cumple. La política está explicada junto a RAMA_PROTEGIDA,
    arriba, y en docs/aislamiento-multi-workload.md §5.
    """
    rev = fuente.get("targetRevision")
    texto = "" if rev is None else str(rev).strip()
    repo = fuente.get("repoURL") or ""

    if fuente.get("chart"):
        if RX_VERSION_CHART.match(texto):
            return None
        return (f"el chart {fuente.get('chart')!r} tiene targetRevision "
                f"{rev!r}. Un chart va a versión exacta X.Y.Z: con un rango o "
                f"un comodín, el mismo commit desplegaría cosas distintas según "
                f"el día y una release nueva se aplicaría sin PR.")

    if texto in ("", "HEAD") or "*" in texto:
        return (f"targetRevision {rev!r} sigue lo que haya en la rama por "
                f"defecto de {repo}, sin PR ni registro. Usa "
                f"{RAMA_PROTEGIDA!r} (solo repos propios) o un tag semver/SHA.")
    if RX_TAG_SEMVER.match(texto) or RX_SHA.match(texto):
        return None
    if texto == RAMA_PROTEGIDA:
        if repo.startswith(org_plataforma):
            return None
        return (f"{repo} no es de la organización de la plataforma "
                f"({org_plataforma}) y su rama {RAMA_PROTEGIDA!r} no la protege "
                f"nadie de aquí: seguirla deja que un tercero despliegue sin PR. "
                f"Fija un tag semver (vX.Y.Z) o un SHA de 40 caracteres "
                f"(alta-workload.py --revision).")
    return (f"targetRevision {rev!r} no está permitido. Solo "
            f"{RAMA_PROTEGIDA!r} (rama protegida, repos propios), un tag "
            f"semver (vX.Y.Z) o un SHA completo. Una rama de feature no está "
            f"protegida y es justo la referencia que alguien olvida apuntando "
            f"a producción.")


def comprobar_revisiones(rel: str, spec: dict, org_plataforma: str) -> None:
    for fuente in fuentes_de(spec):
        motivo = problema_de_revision(fuente, org_plataforma)
        if motivo:
            error(f"{rel}: {motivo}")


# ---------------------------------------------------------------------------
# syncPolicy común a toda Application
# ---------------------------------------------------------------------------

def comprobar_retry(rel: str, spec: dict) -> None:
    """Toda Application reintenta, y con backoff.

    Sin `retry`, un fallo transitorio —la forja tarda, un webhook de admisión
    aún no responde, un CRD recién creado— deja la Application en SyncFailed
    hasta el siguiente cambio en Git, que puede no llegar nunca. Sin
    `backoff`, los reintentos son inmediatos y martillean al apiserver y a la
    forja justo cuando están peor.
    """
    retry = ((spec.get("syncPolicy") or {}).get("retry")) or {}
    limite = retry.get("limit")
    backoff = retry.get("backoff") or {}
    if not isinstance(limite, int) or limite < 1:
        error(f"{rel}: syncPolicy.retry.limit es {limite!r}; pon un entero >= 1 "
              f"(los workloads usan 3). Sin reintentos, un fallo transitorio "
              f"deja la Application en SyncFailed hasta el próximo commit.")
    faltan = [k for k in ("duration", "factor", "maxDuration") if not backoff.get(k)]
    if faltan:
        error(f"{rel}: syncPolicy.retry.backoff sin {', '.join(faltan)}. Copia "
              f"el bloque de plantillas/workload-application.yaml "
              f"(30s, factor 2, máx 10m).")


def comprobar_namespace_gestionado(rel: str, spec: dict, es_workload: bool) -> None:
    """`CreateNamespace=true` y `managedNamespaceMetadata` van juntos.

    `managedNamespaceMetadata` sin `CreateNamespace=true` Argo CD lo ignora en
    silencio: parece que el namespace lleva etiquetas y no las lleva. Y en un
    workload, `CreateNamespace=true` sin `managedNamespaceMetadata` crea un
    namespace sin la etiqueta `managed-by`, que es como se distingue un
    namespace que creó Argo CD de uno que alguien creó a mano.
    """
    politica = spec.get("syncPolicy") or {}
    crea = "CreateNamespace=true" in (politica.get("syncOptions") or [])
    meta = politica.get("managedNamespaceMetadata")
    if meta and not crea:
        error(f"{rel}: declara managedNamespaceMetadata sin CreateNamespace=true; "
              f"Argo CD lo ignora en silencio. Añade CreateNamespace=true o "
              f"quita el bloque.")
    if es_workload and crea and not meta:
        error(f"{rel}: CreateNamespace=true sin managedNamespaceMetadata. Añade "
              f"`managedNamespaceMetadata.labels: {{app.kubernetes.io/managed-by: "
              f"argocd}}` para que el namespace diga quién lo creó.")


# ---------------------------------------------------------------------------
# El motor, la root-app y el orden
# ---------------------------------------------------------------------------

def opciones_de_anotacion(meta: dict) -> set[str]:
    texto = ((meta.get("annotations") or {}).get(
        "argocd.argoproj.io/sync-options")) or ""
    return {o.strip() for o in str(texto).split(",") if o.strip()}


def comprobar_motor(org_plataforma: str) -> None:
    """Las invariantes que impiden que un accidente desinstale Argo CD.

    El razonamiento completo está en overlays/prod/argo-cd.yaml y en
    docs/instalacion-declarativa-argocd.md §2. En corto, hay dos caminos por
    los que el motor puede borrarse a sí mismo, y cada uno tiene su tapón:

      - la root-app poda o borra en cascada la Application del motor:
        sin finalizer (no hay cascada) y `Prune=false,Delete=false` en la
        propia Application (la root-app ni la poda ni la borra);
      - la Application del motor poda lo que su chart deja de emitir:
        `automated.prune: false`.
    """
    rel = APP_MOTOR.relative_to(RAIZ)
    doc = cargar(APP_MOTOR)
    meta = doc.get("metadata") or {}
    spec = doc.get("spec") or {}

    if meta.get("finalizers"):
        error(f"{rel}: el motor lleva finalizers {meta['finalizers']}. Quítalos: "
              f"con `resources-finalizer`, que la root-app borre esta "
              f"Application arrastraría en cascada TODO Argo CD.")
    automated = (spec.get("syncPolicy") or {}).get("automated") or {}
    if automated.get("prune") is not False:
        error(f"{rel}: syncPolicy.automated.prune debe ser false (es "
              f"{automated.get('prune')!r}). Podar el motor es un acto humano: "
              f"un render corto del chart no puede borrar al reconciliador.")
    faltan = {"Prune=false", "Delete=false"} - opciones_de_anotacion(meta)
    if faltan:
        error(f"{rel}: falta {', '.join(sorted(faltan))} en la anotación "
              f"argocd.argoproj.io/sync-options. Es lo que impide que la "
              f"root-app pode o borre esta Application si un render deja de "
              f"emitirla.")
    wave = str((meta.get("annotations") or {}).get("argocd.argoproj.io/sync-wave"))
    if wave != WAVE_MOTOR:
        error(f"{rel}: sync-wave {wave!r}; el motor va en {WAVE_MOTOR!r}, antes "
              f"que los AppProject ({WAVE_PROYECTOS}) y las Applications "
              f"({WAVE_APPS}).")
    comprobar_revisiones(str(rel), spec, org_plataforma)
    comprobar_retry(str(rel), spec)
    comprobar_namespace_gestionado(str(rel), spec, es_workload=False)


def comprobar_root_app(org_plataforma: str) -> None:
    rel = ROOT_APP.relative_to(RAIZ)
    spec = cargar(ROOT_APP).get("spec") or {}
    if spec.get("project") not in PROYECTOS_DE_PLATAFORMA:
        error(f"{rel}: project {spec.get('project')!r}; la root-app gestiona "
              f"AppProjects y Applications y necesita el proyecto de plataforma "
              f"{sorted(PROYECTOS_DE_PLATAFORMA)}.")
    comprobar_revisiones(str(rel), spec, org_plataforma)
    comprobar_retry(str(rel), spec)


def comprobar_kustomization_raiz() -> None:
    """overlays/prod agrega el motor, projects/ y apps/, y nada que no exista.

    Un kustomization que olvida `apps` deja la root-app "Synced" con todos los
    workloads podados (prune: true en la root-app). Uno que lista un fichero
    inexistente rompe el render entero; Kustomize lo dice, pero aquí se dice
    con el nombre del fichero y antes.
    """
    raiz = RAIZ / "overlays" / "prod"
    recursos = recursos_de(raiz / "kustomization.yaml")
    for esperado in ("argo-cd.yaml", "projects", "apps"):
        if esperado not in recursos:
            error(f"overlays/prod/kustomization.yaml: falta `{esperado}` en "
                  f"resources. La root-app podaría todo lo que cuelga de ahí.")
    for directorio in (raiz, DIR_PROYECTOS, DIR_APPS):
        for r in recursos_de(directorio / "kustomization.yaml"):
            if not (directorio / r).exists():
                error(f"{(directorio / 'kustomization.yaml').relative_to(RAIZ)}: "
                      f"lista {r!r}, que no existe. Quita la línea o crea el "
                      f"fichero.")


def comprobar_waves() -> None:
    """La wave es por kind y la fija una vez cada kustomization.

    `commonAnnotations` SOBRESCRIBE lo que diga cada fichero, así que una wave
    distinta escrita a mano en un fichero de projects/ o apps/ no surte efecto
    y además engaña a quien la lee. Se exige la de su directorio o ninguna.
    """
    for directorio, wave in ((DIR_PROYECTOS, WAVE_PROYECTOS), (DIR_APPS, WAVE_APPS)):
        kust = directorio / "kustomization.yaml"
        comun = str((cargar(kust).get("commonAnnotations") or {}).get(
            "argocd.argoproj.io/sync-wave"))
        if comun != wave:
            error(f"{kust.relative_to(RAIZ)}: commonAnnotations sync-wave es "
                  f"{comun!r}; debe ser {wave!r}. Motor -2, AppProjects 0, "
                  f"Applications 1: una Application antes que su proyecto queda "
                  f"en error permanente.")
        for ruta in ficheros_yaml(directorio):
            propia = ((cargar(ruta).get("metadata") or {}).get("annotations") or {}
                      ).get("argocd.argoproj.io/sync-wave")
            if propia is not None and str(propia) != wave:
                error(f"{ruta.relative_to(RAIZ)}: sync-wave {propia!r} en el "
                      f"fichero, pero el kustomization la sobrescribe con "
                      f"{wave!r}. Quita la anotación: no surte efecto.")


# ---------------------------------------------------------------------------
# config/argo-cd/values.yaml
# ---------------------------------------------------------------------------

def comprobar_valores_del_motor() -> None:
    """Endurecimiento mínimo de Argo CD que no debe perderse en un refactor."""
    rel = VALORES_MOTOR.relative_to(RAIZ)
    valores = cargar(VALORES_MOTOR)

    crds = valores.get("crds") or {}
    if crds.get("keep") is not True:
        error(f"{rel}: crds.keep debe ser true. Si los CRDs se borran, el "
              f"apiserver borra con ellos TODAS las Application y AppProject.")
    opciones = {o.strip() for o in str((crds.get("annotations") or {}).get(
        "argocd.argoproj.io/sync-options", "")).split(",") if o.strip()}
    faltan = {"Prune=false", "Delete=false"} - opciones
    if faltan:
        error(f"{rel}: crds.annotations sync-options sin "
              f"{', '.join(sorted(faltan))}. Argo CD no debe podar ni borrar "
              f"sus propios CRDs.")

    configs = valores.get("configs") or {}
    rbac = configs.get("rbac") or {}
    if rbac.get("policy.default", None) != "":
        error(f"{rel}: configs.rbac.policy.default es "
              f"{rbac.get('policy.default')!r}; debe ser '' (vacío). Lo que se "
              f"pone ahí lo hereda todo usuario autenticado y no se recorta con "
              f"`deny`.")
    if str((configs.get("cm") or {}).get("exec.enabled", "false")).lower() != "false":
        error(f"{rel}: configs.cm.exec.enabled debe ser false. Una terminal en "
              f"los pods desde la UI salta todo el modelo de PR.")

    for comp in COMPONENTES_CON_RECURSOS:
        recursos = ((valores.get(comp) or {}).get("resources")) or {}
        for tipo in ("requests", "limits"):
            bloque = recursos.get(tipo) or {}
            faltan = [k for k in ("cpu", "memory") if not bloque.get(k)]
            if faltan:
                error(f"{rel}: {comp}.resources.{tipo} sin "
                      f"{', '.join(faltan)}. Todo componente del motor declara "
                      f"requests y limits de cpu y memoria.")


def main() -> int:
    org_plataforma = organizacion(repo_de_plataforma())

    comprobar_version_del_chart()
    comprobar_repo_de_plataforma()
    comprobar_marcadores_de_plantilla()
    comprobar_kustomization_raiz()
    comprobar_waves()
    comprobar_motor(org_plataforma)
    comprobar_root_app(org_plataforma)
    comprobar_valores_del_motor()

    recursos_proyectos = recursos_de(DIR_PROYECTOS / "kustomization.yaml")
    recursos_apps = recursos_de(DIR_APPS / "kustomization.yaml")

    # --- Un AppProject por fichero, y todos declarados en su kustomization ---
    proyectos: dict[str, dict] = {}
    for ruta in ficheros_yaml(DIR_PROYECTOS):
        doc = cargar(ruta)
        if doc.get("kind") != "AppProject":
            error(f"{ruta.relative_to(RAIZ)}: se esperaba kind AppProject, "
                  f"encontrado {doc.get('kind')!r}")
            continue
        nombre = doc.get("metadata", {}).get("name")
        if nombre != ruta.stem:
            error(f"{ruta.relative_to(RAIZ)}: metadata.name es {nombre!r} pero "
                  f"el fichero se llama {ruta.stem!r}")
        if ruta.name not in recursos_proyectos:
            error(f"overlays/prod/projects/kustomization.yaml: falta {ruta.name}; el "
                  f"AppProject existe en el repo pero no se aplica")
        proyectos[nombre] = doc

    # --- Una Application por fichero, coherente con su AppProject -----------
    workloads_con_app: set[str] = set()
    for ruta in ficheros_yaml(DIR_APPS):
        doc = cargar(ruta)
        rel = ruta.relative_to(RAIZ)
        if doc.get("kind") != "Application":
            error(f"{rel}: se esperaba kind Application, encontrado "
                  f"{doc.get('kind')!r}")
            continue

        nombre = doc.get("metadata", {}).get("name")
        if nombre != ruta.stem:
            error(f"{rel}: metadata.name es {nombre!r} pero el fichero se "
                  f"llama {ruta.stem!r}")
        if ruta.name not in recursos_apps:
            error(f"overlays/prod/apps/kustomization.yaml: falta {ruta.name}; la "
                  f"Application existe en el repo pero no se aplica")

        spec = doc.get("spec", {})
        proyecto = spec.get("project")
        workloads_con_app.add(proyecto)

        if proyecto == "default":
            error(f"{rel}: project 'default' no restringe nada. Cada workload "
                  f"necesita su propio AppProject.")
            continue
        if proyecto in PROYECTOS_DE_PLATAFORMA:
            error(f"{rel}: project {proyecto!r} es de plataforma; un workload "
                  f"no debe usarlo (tiene permisos cluster-scoped).")
            continue
        if proyecto != nombre:
            error(f"{rel}: project es {proyecto!r} pero la Application se "
                  f"llama {nombre!r}. El modelo es 1 workload = 1 AppProject "
                  f"homónimo.")
        if proyecto not in proyectos:
            error(f"{rel}: project {proyecto!r} no existe en projects/. La "
                  f"Application quedaría en error permanente.")
            continue

        pspec = proyectos[proyecto].get("spec", {})

        # Todos los repos de la Application deben estar permitidos por el
        # AppProject.
        #
        # `source` (una fuente) y `sources` (varias) son excluyentes en Argo CD,
        # y aquí se aceptan las dos. El multi-source es el patrón "chart de
        # terceros + mis valores en mi repo", que el propio motor usa en
        # overlays/prod/argo-cd.yaml; leer solo `source` hacía que un workload
        # con esa forma se rechazase con `repoURL None no está en sourceRepos`,
        # un mensaje que no explica la causa.
        fuentes = fuentes_de(spec)
        if not fuentes:
            error(f"{rel}: no declara ni `source` ni `sources`.")
        permitidos = pspec.get("sourceRepos", [])
        for fuente in fuentes:
            repo = fuente.get("repoURL")
            if repo not in permitidos:
                error(f"{rel}: repoURL {repo!r} no está en sourceRepos de "
                      f"overlays/prod/projects/{proyecto}.yaml ({permitidos}). "
                      f"Argo CD rechazaría el sync.")

        # Un workload lee de UN repositorio (el modelo es 1 workload = 1 repo).
        # Que use varias fuentes es legítimo —un chart público más su repo—,
        # pero solo una puede ser suya: si hay dos repos de código propio, son
        # dos workloads o el AppProject está de más.
        repos_git = {f.get("repoURL") for f in fuentes if not f.get("chart")}
        if len(repos_git) > 1:
            error(f"{rel}: declara {len(repos_git)} repositorios Git de código "
                  f"({sorted(repos_git)}). El modelo es 1 workload = 1 repo; "
                  f"las fuentes adicionales solo pueden ser charts públicos.")

        # El arquetipo es opcional, pero si está tiene que ser uno de los que el
        # laboratorio sabe sembrar; si no, `levantar.sh` caería al de por
        # defecto en silencio y probarías otra cosa de la que crees.
        arquetipo = (doc.get("metadata", {}).get("annotations") or {}).get(
            "argo-cd-labs.dev/arquetipo")
        if arquetipo is not None and arquetipo not in ARQUETIPOS:
            error(f"{rel}: arquetipo {arquetipo!r} desconocido. Los que el "
                  f"laboratorio sabe sembrar son {sorted(ARQUETIPOS)} "
                  f"(ver lab/workload/seeds/ y docs/arquetipos.md).")

        # El namespace debe estar permitido, y sin comodines.
        destino = spec.get("destination", {})
        ns = destino.get("namespace")
        servidor = destino.get("server")
        destinos = pspec.get("destinations", [])
        casa = any(
            d.get("namespace") == ns and d.get("server") == servidor
            for d in destinos
        )
        if not casa:
            error(f"{rel}: destino {servidor}/{ns} no está en destinations de "
                  f"overlays/prod/projects/{proyecto}.yaml ({destinos}).")
        # Comodín en CUALQUIER posición y en cualquiera de los dos campos:
        # `wiki-*` es tan abierto como `*` en cuanto alguien crea `wiki-otro`,
        # y un `server: '*'` confina el namespace pero no el clúster.
        for d in destinos:
            for campo in ("namespace", "server"):
                if "*" in str(d.get(campo, "")):
                    error(f"overlays/prod/projects/{proyecto}.yaml: destinations "
                          f"con comodín en {campo} ({d.get(campo)!r}). Un "
                          f"workload se confina a un namespace y un servidor "
                          f"exactos; escribe los dos sin '*'.")
        if servidor != SERVIDOR_ESPERADO:
            error(f"{rel}: destination.server es {servidor!r}; se esperaba "
                  f"{SERVIDOR_ESPERADO!r} mientras haya un solo clúster.")

        # El namespace lo crea Argo CD; si no, el repo tendría que declararlo
        # y necesitaría permisos cluster-scoped.
        opciones = (spec.get("syncPolicy") or {}).get("syncOptions") or []
        if "CreateNamespace=true" not in opciones:
            error(f"{rel}: falta CreateNamespace=true en syncOptions. Sin él "
                  f"el namespace no se crea y el repo no puede declararlo.")
        comprobar_namespace_gestionado(str(rel), spec, es_workload=True)
        comprobar_retry(str(rel), spec)
        comprobar_revisiones(str(rel), spec, org_plataforma)

        # Un workload solo puede crear un recurso cluster-scoped: Namespace,
        # y porque `CreateNamespace=true` lo exige (el primer sync falla sin
        # él). Cualquier otra entrada aquí abre permisos que nadie ha pedido.
        permitido = [{"group": "", "kind": "Namespace"}]
        whitelist = pspec.get("clusterResourceWhitelist")
        if whitelist != permitido:
            error(f"overlays/prod/projects/{proyecto}.yaml: clusterResourceWhitelist debe ser "
                  f"exactamente {permitido} (solo Namespace, que "
                  f"`CreateNamespace=true` necesita). Encontrado: {whitelist}")

    # --- AppProjects de workload sin Application: alta a medias -------------
    for nombre in proyectos:
        if nombre in PROYECTOS_DE_PLATAFORMA:
            continue
        if nombre not in workloads_con_app:
            error(f"overlays/prod/projects/{nombre}.yaml: AppProject sin Application en "
                  f"overlays/prod/apps/. El alta está a medias.")

    if errores:
        print(f"✗ {len(errores)} incoherencia(s):\n", file=sys.stderr)
        for e in errores:
            print(f"  - {e}", file=sys.stderr)
        return 1

    print(f"✓ {len(workloads_con_app)} workload(s) coherentes.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
