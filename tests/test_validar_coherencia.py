"""Tests de scripts/validar-coherencia.py.

Cada regla del validador tiene aquí un test que la ROMPE a propósito sobre un
árbol mínimo y comprueba que el validador la detecta, con su mensaje. Un
validador cuyas reglas no se han visto fallar nunca es un validador del que no
se sabe si funciona: una regla con un `if` invertido pasa en verde para
siempre.

El árbol mínimo (`ArbolMinimo`) es un workload y la plataforma, con la misma
forma que overlays/prod pero sin comentarios ni ejemplos: lo justo para que
pase. Cada test parte de él, cambia UNA cosa y espera UN error concreto. Así,
cuando un test falla, dice qué regla se ha roto y no qué fichero.

Y un test más, el último, corre el validador sobre el árbol REAL: es el que
impide que se añada una regla que el propio repo incumple.

    Uso:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import copy
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

import yaml

RAIZ_REPO = pathlib.Path(__file__).resolve().parent.parent
VALIDADOR = RAIZ_REPO / "scripts" / "validar-coherencia.py"

ORG = "https://forja.example/org"
REPO_PLATAFORMA = f"{ORG}/plataforma.git"
REPO_WORKLOAD = f"{ORG}/workload-demo.git"
SERVIDOR = "https://kubernetes.default.svc"

RETRY = {"limit": 3, "backoff": {"duration": "30s", "factor": 2,
                                 "maxDuration": "10m"}}
RECURSOS = {"requests": {"cpu": "10m", "memory": "32Mi"},
            "limits": {"cpu": "100m", "memory": "128Mi"}}


def proyecto_workload(nombre: str = "demo", repo: str = REPO_WORKLOAD) -> dict:
    return {
        "apiVersion": "argoproj.io/v1alpha1",
        "kind": "AppProject",
        "metadata": {"name": nombre, "namespace": "argocd"},
        "spec": {
            "sourceRepos": [repo],
            "destinations": [{"server": SERVIDOR, "namespace": nombre}],
            "clusterResourceWhitelist": [{"group": "", "kind": "Namespace"}],
        },
    }


def app_workload(nombre: str = "demo", repo: str = REPO_WORKLOAD,
                 revision: str = "main") -> dict:
    return {
        "apiVersion": "argoproj.io/v1alpha1",
        "kind": "Application",
        "metadata": {
            "name": nombre, "namespace": "argocd",
            "annotations": {"argo-cd-labs.dev/arquetipo": "stateless"},
            "finalizers": ["resources-finalizer.argocd.argoproj.io"],
        },
        "spec": {
            "project": nombre,
            "source": {"repoURL": repo, "targetRevision": revision,
                       "path": "overlays/prod"},
            "destination": {"server": SERVIDOR, "namespace": nombre},
            "syncPolicy": {
                "automated": {"selfHeal": True, "prune": False},
                "syncOptions": ["CreateNamespace=true", "ServerSideApply=true"],
                "managedNamespaceMetadata": {
                    "labels": {"app.kubernetes.io/managed-by": "argocd"}},
                "retry": copy.deepcopy(RETRY),
            },
        },
    }


class ArbolMinimo:
    """Un árbol con la forma del repo que el validador da por bueno.

    Los documentos viven en `self.docs` (ruta relativa -> objeto) para que cada
    test los mute como datos antes de escribirlos, en vez de editar YAML como
    texto.
    """

    def __init__(self) -> None:
        self.install_sh = (f'CHART_VERSION="1.2.3"\n'
                           f'PLATFORM_REPO="{REPO_PLATAFORMA}"\n')
        self.docs: dict[str, dict] = {
            "overlays/prod/kustomization.yaml": {
                "resources": ["argo-cd.yaml", "projects", "apps"]},
            "overlays/prod/projects/kustomization.yaml": {
                "resources": ["platform.yaml", "demo.yaml"],
                "commonAnnotations": {"argocd.argoproj.io/sync-wave": "0"}},
            "overlays/prod/apps/kustomization.yaml": {
                "resources": ["demo.yaml"],
                "commonAnnotations": {"argocd.argoproj.io/sync-wave": "1"}},
            "overlays/prod/projects/platform.yaml": {
                "apiVersion": "argoproj.io/v1alpha1", "kind": "AppProject",
                "metadata": {"name": "platform", "namespace": "argocd"},
                "spec": {"sourceRepos": [REPO_PLATAFORMA],
                         "destinations": [{"server": SERVIDOR, "namespace": "*"}],
                         "clusterResourceWhitelist": [{"group": "*", "kind": "*"}]},
            },
            "overlays/prod/projects/demo.yaml": proyecto_workload(),
            "overlays/prod/apps/demo.yaml": app_workload(),
            "overlays/prod/argo-cd.yaml": {
                "apiVersion": "argoproj.io/v1alpha1", "kind": "Application",
                "metadata": {
                    "name": "argo-cd", "namespace": "argocd",
                    "annotations": {
                        "argocd.argoproj.io/sync-wave": "-2",
                        "argocd.argoproj.io/sync-options": "Prune=false,Delete=false"},
                },
                "spec": {
                    "project": "platform",
                    "sources": [
                        {"repoURL": "https://charts.example", "chart": "argo-cd",
                         "targetRevision": "1.2.3",
                         "helm": {"valueFiles": ["$values/config/argo-cd/values.yaml"]}},
                        {"repoURL": REPO_PLATAFORMA, "targetRevision": "main",
                         "ref": "values"},
                    ],
                    "destination": {"server": SERVIDOR, "namespace": "argocd"},
                    "syncPolicy": {
                        "automated": {"selfHeal": True, "prune": False},
                        "syncOptions": ["ServerSideApply=true", "CreateNamespace=true"],
                        "retry": copy.deepcopy(RETRY),
                    },
                },
            },
            "bootstrap/root-app.yaml": {
                "apiVersion": "argoproj.io/v1alpha1", "kind": "Application",
                "metadata": {"name": "root-app", "namespace": "argocd"},
                "spec": {
                    "project": "platform",
                    "source": {"repoURL": REPO_PLATAFORMA, "targetRevision": "main",
                               "path": "overlays/prod"},
                    "destination": {"server": SERVIDOR, "namespace": "argocd"},
                    "syncPolicy": {"automated": {"prune": True, "selfHeal": True},
                                   "retry": copy.deepcopy(RETRY)},
                },
            },
            "config/argo-cd/values.yaml": {
                "crds": {"keep": True, "annotations": {
                    "argocd.argoproj.io/sync-options":
                        "ServerSideApply=true,Prune=false,Delete=false"}},
                "configs": {"cm": {"exec.enabled": "false"},
                            "rbac": {"policy.default": ""}},
                **{c: {"resources": copy.deepcopy(RECURSOS)} for c in (
                    "controller", "repoServer", "server", "redis",
                    "applicationSet", "dex")},
            },
        }

    # Atajos a los documentos que más se tocan.
    @property
    def app(self) -> dict:
        return self.docs["overlays/prod/apps/demo.yaml"]

    @property
    def proyecto(self) -> dict:
        return self.docs["overlays/prod/projects/demo.yaml"]

    @property
    def motor(self) -> dict:
        return self.docs["overlays/prod/argo-cd.yaml"]

    @property
    def valores(self) -> dict:
        return self.docs["config/argo-cd/values.yaml"]

    def escribir(self, raiz: pathlib.Path) -> None:
        for rel, doc in self.docs.items():
            ruta = raiz / rel
            ruta.parent.mkdir(parents=True, exist_ok=True)
            ruta.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        (raiz / "scripts").mkdir(exist_ok=True)
        (raiz / "scripts" / "install.sh").write_text(self.install_sh, encoding="utf-8")
        (raiz / "lab" / "workload" / "seeds" / "stateless").mkdir(parents=True)


def validar(raiz: pathlib.Path) -> "subprocess.CompletedProcess[str]":
    entorno = dict(os.environ, VALIDAR_COHERENCIA_RAIZ=str(raiz))
    return subprocess.run([sys.executable, str(VALIDADOR)], env=entorno,
                          capture_output=True, text=True, check=False)


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.arbol = ArbolMinimo()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.raiz = pathlib.Path(self._tmp.name)

    def ejecutar(self) -> "subprocess.CompletedProcess[str]":
        self.arbol.escribir(self.raiz)
        return validar(self.raiz)

    def assertPasa(self) -> None:
        r = self.ejecutar()
        self.assertEqual(r.returncode, 0, r.stderr)

    def assertDetecta(self, *fragmentos: str) -> None:
        """Falla con código 1 y CADA fragmento aparece en algún error."""
        r = self.ejecutar()
        self.assertEqual(r.returncode, 1,
                         f"se esperaba fallo y pasó:\n{r.stdout}{r.stderr}")
        for f in fragmentos:
            self.assertIn(f, r.stderr)


class ArbolMinimoPasa(Base):
    def test_arbol_minimo_es_valido(self) -> None:
        # Si esto falla, todos los demás tests están probando el fixture y no
        # la regla.
        self.assertPasa()


class Bootstrap(Base):
    def test_version_del_chart_divergente(self) -> None:
        self.arbol.install_sh = self.arbol.install_sh.replace("1.2.3", "1.2.4")
        self.assertDetecta("versión del chart argo-cd divergente")

    def test_root_app_no_lee_el_repo_de_plataforma(self) -> None:
        self.arbol.install_sh = self.arbol.install_sh.replace(
            REPO_PLATAFORMA, f"{ORG}/otro.git")
        self.assertDetecta("PLATFORM_REPO de install.sh")

    def test_values_del_motor_de_otro_repo(self) -> None:
        self.arbol.motor["spec"]["sources"][1]["repoURL"] = f"{ORG}/otro.git"
        self.assertDetecta("la fuente `ref: values` lee")

    def test_root_app_fuera_del_proyecto_de_plataforma(self) -> None:
        self.arbol.docs["bootstrap/root-app.yaml"]["spec"]["project"] = "demo"
        self.assertDetecta("la root-app gestiona")


class Ficheros(Base):
    def test_nombre_distinto_del_fichero(self) -> None:
        self.arbol.app["metadata"]["name"] = "otro"
        self.assertDetecta("metadata.name es 'otro' pero el fichero se llama 'demo'")

    def test_proyecto_nombre_distinto_del_fichero(self) -> None:
        self.arbol.proyecto["metadata"]["name"] = "otro"
        self.assertDetecta("metadata.name es 'otro'")

    def test_app_no_listada_en_su_kustomization(self) -> None:
        self.arbol.docs["overlays/prod/apps/kustomization.yaml"]["resources"] = []
        self.assertDetecta("apps/kustomization.yaml: falta demo.yaml")

    def test_proyecto_no_listado_en_su_kustomization(self) -> None:
        self.arbol.docs["overlays/prod/projects/kustomization.yaml"]["resources"] = [
            "platform.yaml"]
        self.assertDetecta("projects/kustomization.yaml: falta demo.yaml")

    def test_kustomization_lista_fichero_inexistente(self) -> None:
        self.arbol.docs["overlays/prod/apps/kustomization.yaml"]["resources"].append(
            "fantasma.yaml")
        self.assertDetecta("lista 'fantasma.yaml', que no existe")

    def test_kustomization_raiz_sin_apps(self) -> None:
        self.arbol.docs["overlays/prod/kustomization.yaml"]["resources"].remove("apps")
        self.assertDetecta("falta `apps` en resources")

    def test_marcador_de_plantilla_sin_sustituir(self) -> None:
        self.arbol.app["spec"]["source"]["targetRevision"] = "REVISION"
        self.assertDetecta("queda el marcador 'REVISION'")


class Proyectos(Base):
    def test_project_default(self) -> None:
        self.arbol.app["spec"]["project"] = "default"
        self.assertDetecta("project 'default' no restringe nada")

    def test_workload_en_proyecto_de_plataforma(self) -> None:
        self.arbol.app["spec"]["project"] = "platform"
        self.assertDetecta("es de plataforma")

    def test_project_distinto_del_nombre(self) -> None:
        self.arbol.docs["overlays/prod/projects/otro.yaml"] = proyecto_workload("otro")
        self.arbol.docs["overlays/prod/projects/kustomization.yaml"]["resources"].append(
            "otro.yaml")
        self.arbol.app["spec"]["project"] = "otro"
        self.assertDetecta("1 workload = 1 AppProject")

    def test_application_sin_appproject(self) -> None:
        del self.arbol.docs["overlays/prod/projects/demo.yaml"]
        self.arbol.docs["overlays/prod/projects/kustomization.yaml"]["resources"] = [
            "platform.yaml"]
        self.assertDetecta("project 'demo' no existe en projects/")

    def test_appproject_sin_application(self) -> None:
        del self.arbol.docs["overlays/prod/apps/demo.yaml"]
        self.arbol.docs["overlays/prod/apps/kustomization.yaml"]["resources"] = []
        self.assertDetecta("AppProject sin Application")

    def test_repo_fuera_de_source_repos(self) -> None:
        self.arbol.proyecto["spec"]["sourceRepos"] = [f"{ORG}/otro.git"]
        self.assertDetecta("no está en sourceRepos")

    def test_destino_fuera_de_destinations(self) -> None:
        self.arbol.app["spec"]["destination"]["namespace"] = "ajeno"
        self.assertDetecta("no está en destinations")

    def test_comodin_en_namespace(self) -> None:
        self.arbol.proyecto["spec"]["destinations"].append(
            {"server": SERVIDOR, "namespace": "demo-*"})
        self.assertDetecta("comodín en namespace")

    def test_comodin_en_server(self) -> None:
        self.arbol.proyecto["spec"]["destinations"].append(
            {"server": "*", "namespace": "demo"})
        self.assertDetecta("comodín en server")

    def test_cluster_resource_whitelist_ampliada(self) -> None:
        self.arbol.proyecto["spec"]["clusterResourceWhitelist"].append(
            {"group": "", "kind": "PersistentVolume"})
        self.assertDetecta("clusterResourceWhitelist debe ser exactamente")

    def test_cluster_resource_whitelist_vacia(self) -> None:
        self.arbol.proyecto["spec"]["clusterResourceWhitelist"] = []
        self.assertDetecta("clusterResourceWhitelist debe ser exactamente")


class SyncPolicy(Base):
    def test_sin_create_namespace(self) -> None:
        opciones = self.arbol.app["spec"]["syncPolicy"]["syncOptions"]
        opciones.remove("CreateNamespace=true")
        self.assertDetecta("falta CreateNamespace=true",
                           "managedNamespaceMetadata sin CreateNamespace=true")

    def test_create_namespace_sin_metadata(self) -> None:
        del self.arbol.app["spec"]["syncPolicy"]["managedNamespaceMetadata"]
        self.assertDetecta("CreateNamespace=true sin managedNamespaceMetadata")

    def test_sin_retry(self) -> None:
        del self.arbol.app["spec"]["syncPolicy"]["retry"]
        self.assertDetecta("syncPolicy.retry.limit es None")

    def test_retry_sin_backoff(self) -> None:
        del self.arbol.app["spec"]["syncPolicy"]["retry"]["backoff"]
        self.assertDetecta("syncPolicy.retry.backoff sin duration, factor, maxDuration")

    def test_root_app_sin_retry(self) -> None:
        del self.arbol.docs["bootstrap/root-app.yaml"]["spec"]["syncPolicy"]["retry"]
        self.assertDetecta("bootstrap/root-app.yaml: syncPolicy.retry.limit")


class Revisiones(Base):
    def _con(self, revision, repo: str = REPO_WORKLOAD) -> None:
        self.arbol.app["spec"]["source"]["repoURL"] = repo
        self.arbol.app["spec"]["source"]["targetRevision"] = revision
        self.arbol.proyecto["spec"]["sourceRepos"] = [repo]

    def test_main_en_repo_propio_pasa(self) -> None:
        self._con("main")
        self.assertPasa()

    def test_tag_semver_pasa(self) -> None:
        self._con("v1.4.0", "https://otra-forja.example/tercero/repo.git")
        self.assertPasa()

    def test_sha_pasa(self) -> None:
        self._con("0123456789abcdef0123456789abcdef01234567",
                  "https://otra-forja.example/tercero/repo.git")
        self.assertPasa()

    def test_head(self) -> None:
        self._con("HEAD")
        self.assertDetecta("targetRevision 'HEAD' sigue lo que haya")

    def test_vacio(self) -> None:
        self._con("")
        self.assertDetecta("targetRevision '' sigue lo que haya")

    def test_comodin(self) -> None:
        self._con("*")
        self.assertDetecta("targetRevision '*' sigue lo que haya")

    def test_rama_que_no_es_main(self) -> None:
        self._con("feature/prueba")
        self.assertDetecta("targetRevision 'feature/prueba' no está permitido")

    def test_main_en_repo_ajeno(self) -> None:
        self._con("main", "https://otra-forja.example/tercero/repo.git")
        self.assertDetecta("no es de la organización de la plataforma")

    def test_sha_corto(self) -> None:
        self._con("0123456")
        self.assertDetecta("no está permitido")

    def test_chart_con_rango(self) -> None:
        self.arbol.motor["spec"]["sources"][0]["targetRevision"] = "1.*"
        self.arbol.install_sh = self.arbol.install_sh.replace("1.2.3", "1.*")
        self.assertDetecta("Un chart va a versión exacta")

    def test_root_app_en_otra_rama(self) -> None:
        self.arbol.docs["bootstrap/root-app.yaml"]["spec"]["source"][
            "targetRevision"] = "develop"
        self.assertDetecta("bootstrap/root-app.yaml: targetRevision 'develop'")


class Motor(Base):
    def test_motor_con_finalizer(self) -> None:
        self.arbol.motor["metadata"]["finalizers"] = [
            "resources-finalizer.argocd.argoproj.io"]
        self.assertDetecta("el motor lleva finalizers")

    def test_motor_con_prune(self) -> None:
        self.arbol.motor["spec"]["syncPolicy"]["automated"]["prune"] = True
        self.assertDetecta("syncPolicy.automated.prune debe ser false")

    def test_motor_sin_prune_explicito(self) -> None:
        del self.arbol.motor["spec"]["syncPolicy"]["automated"]["prune"]
        self.assertDetecta("syncPolicy.automated.prune debe ser false")

    def test_motor_podable_por_la_root_app(self) -> None:
        self.arbol.motor["metadata"]["annotations"][
            "argocd.argoproj.io/sync-options"] = "Prune=false"
        self.assertDetecta("falta Delete=false en la anotación")

    def test_motor_en_otra_wave(self) -> None:
        self.arbol.motor["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"] = "0"
        self.assertDetecta("el motor va en '-2'")

    def test_wave_de_apps_cambiada(self) -> None:
        self.arbol.docs["overlays/prod/apps/kustomization.yaml"][
            "commonAnnotations"]["argocd.argoproj.io/sync-wave"] = "0"
        self.assertDetecta("commonAnnotations sync-wave es '0'; debe ser '1'")

    def test_wave_en_fichero_que_el_kustomization_pisa(self) -> None:
        self.arbol.app["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"] = "5"
        self.assertDetecta("Quita la anotación: no surte efecto")


class Valores(Base):
    def test_crds_sin_keep(self) -> None:
        self.arbol.valores["crds"]["keep"] = False
        self.assertDetecta("crds.keep debe ser true")

    def test_crds_borrables(self) -> None:
        self.arbol.valores["crds"]["annotations"][
            "argocd.argoproj.io/sync-options"] = "ServerSideApply=true"
        self.assertDetecta("crds.annotations sync-options sin Delete=false, Prune=false")

    def test_policy_default_con_rol(self) -> None:
        self.arbol.valores["configs"]["rbac"]["policy.default"] = "role:readonly"
        self.assertDetecta("configs.rbac.policy.default es 'role:readonly'")

    def test_policy_default_ausente(self) -> None:
        del self.arbol.valores["configs"]["rbac"]["policy.default"]
        self.assertDetecta("configs.rbac.policy.default es None")

    def test_exec_habilitado(self) -> None:
        self.arbol.valores["configs"]["cm"]["exec.enabled"] = "true"
        self.assertDetecta("exec.enabled debe ser false")

    def test_componente_sin_limits(self) -> None:
        del self.arbol.valores["repoServer"]["resources"]["limits"]
        self.assertDetecta("repoServer.resources.limits sin cpu, memory")

    def test_componente_sin_requests_de_memoria(self) -> None:
        del self.arbol.valores["redis"]["resources"]["requests"]["memory"]
        self.assertDetecta("redis.resources.requests sin memory")


class ArbolReal(unittest.TestCase):
    """El repo, tal cual, cumple todas las reglas."""

    def test_el_repo_pasa(self) -> None:
        entorno = {k: v for k, v in os.environ.items()
                   if k != "VALIDAR_COHERENCIA_RAIZ"}
        r = subprocess.run([sys.executable, str(VALIDADOR)], env=entorno,
                           capture_output=True, text=True, check=False)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
