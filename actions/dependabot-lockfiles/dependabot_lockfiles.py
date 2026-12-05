# --------------------------------------------------------------------------------------------------------------------
# Copyright (c) 2026 Roberto Oliveira / Tudo em Código.
# Autor: Roberto Oliveira | Criação: 2026-11-24
# Licenciado sob a Licença Apache, Versão 2.0. Consulte LICENSE e NOTICE na raiz.
# --------------------------------------------------------------------------------------------------------------------

"""Regeneração segura dos packages.lock.json em PRs do Dependabot (NuGet).

Três subcomandos, um por job do dependabot-lockfiles.yml (privilégios separados):

  avaliar  decide se o PR qualifica (autor, origem, ramo, arquivos e diff); só lê a API; sem código do PR
  coletar  copia os packages.lock.json do workspace (depois do restore) para uma pasta de artefato; sem git
  aplicar  valida o artefato (dado não confiável), grava SÓ os lockfiles, commita e envia; sem código do PR

Tudo que vem do PR ou do artefato é tratado como dado hostil: validado por lista de permissão e nunca interpolado em
shell. As funções puras (evaluate_*, validate_*) são o contrato testado em tests/test_dependabot_lockfiles.py.
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any

DEPENDABOT_LOGIN = "dependabot[bot]"
BRANCH_PREFIX = "dependabot/nuget/"
LOCKFILE_NAME = "packages.lock.json"
PROPS_NAME = "Directory.Packages.props"

MAX_FILES = 100  # um PR do Dependabot de NuGet mexe em poucos arquivos; acima disso, não é o caso comum
MAX_PATH_LENGTH = 300
MAX_LOCKFILE_BYTES = 5 * 1024 * 1024
MAX_LOCKFILES = 100
MAX_DEPTH = 6

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
# Nome de ramo conservador (o git aceita mais): sem "..", sem espaço, sem caractere de shell
BRANCH_RE = re.compile(r"^dependabot/nuget/[A-Za-z0-9_][A-Za-z0-9._-]*(/[A-Za-z0-9_][A-Za-z0-9._-]*)*$")
SEGMENT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")  # sem ponto inicial: nada de ".git", ".github", ".."
BASE_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,100}$")
VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+-]{0,63}$")
# Linha que o Dependabot pode acrescentar/remover sozinha: indentação só com espaços, só Include e Version, sem
# Condition, sem outros atributos, sem filhos, sem comentário; versão sem espaço nem $ ( ) @ %.
STRICT_PACKAGE_VERSION_RE = re.compile(
    r'^ *<PackageVersion Include="[A-Za-z0-9._-]{1,100}" Version="[0-9A-Za-z][0-9A-Za-z.+-]{0,63}" />$'
)
ITEMGROUP_OPEN_RE = re.compile(r"^\s*<ItemGroup(\s[^<>]*)?>\s*$")
ITEMGROUP_CLOSE_RE = re.compile(r"^\s*</ItemGroup>\s*$")
PACKAGE_VERSION_RE = re.compile(r'^\s*<PackageVersion\b(?P<pre>[^<>]*?\bVersion=")(?P<ver>[^"<>]*)(?P<post>"[^<>]*?)/>\s*$')
PRUNED_DIRS = frozenset({".git", "obj", "bin", "node_modules"})


# ----------------------------------------------------------------------------------------------------------------------
# Funções puras: decisão de qualificação
# ----------------------------------------------------------------------------------------------------------------------


def safe_relative_path(path: Any) -> bool:
    """Caminho relativo POSIX de segmentos simples: sem '..', sem ponto inicial, sem barra invertida, tamanho limitado."""
    if not isinstance(path, str) or not path or len(path) > MAX_PATH_LENGTH or "\\" in path or "\x00" in path:
        return False
    if path.startswith("/"):
        return False
    parts = path.split("/")
    return len(parts) <= MAX_DEPTH and all(SEGMENT_RE.fullmatch(part) for part in parts)


def valid_branch(ref: Any) -> bool:
    """Ramo dependabot/nuget/* de nome simples: sem '..', sem segmento iniciado por ponto, sem '.lock' nem '.' no fim."""
    return isinstance(ref, str) and bool(BRANCH_RE.fullmatch(ref)) and ".." not in ref and not ref.endswith((".lock", "."))


def evaluate_pull_request(pr: Any, repository: str, base_branch: str) -> str | None:
    """Retorna o motivo da recusa (texto fixo, sem dado do PR) ou None se o PR é do Dependabot, do mesmo repositório."""
    if not isinstance(pr, dict):
        return "resposta inesperada da API"
    user, head, base = pr.get("user"), pr.get("head"), pr.get("base")
    if not isinstance(user, dict) or not isinstance(head, dict) or not isinstance(base, dict):
        return "resposta inesperada da API"
    if pr.get("state") != "open":
        return "o PR não está aberto"
    if user.get("login") != DEPENDABOT_LOGIN or user.get("type") != "Bot":
        return "o autor do PR não é o Dependabot"
    head_repo = head.get("repo")
    if not isinstance(head_repo, dict) or head_repo.get("fork") is not False:
        return "o ramo do PR não é do próprio repositório (fork ou repositório removido)"
    if not repository or str(head_repo.get("full_name", "")).lower() != repository.lower():
        return "o ramo do PR não é do próprio repositório (fork ou repositório removido)"
    ref = head.get("ref")
    if not valid_branch(ref):
        return f"o ramo do PR não começa com {BRANCH_PREFIX} ou tem nome fora do padrão"
    if base.get("ref") != base_branch:
        return "o PR não visa o ramo base esperado"
    if not isinstance(head.get("sha"), str) or not SHA_RE.fullmatch(head["sha"]):
        return "SHA do ramo do PR inválido"
    return None


def _loose_normalize(line: str) -> tuple[str, str | None]:
    """Linha <PackageVersion ...> fora do formato estrito: devolve (linha com o valor de Version mascarado, valor)."""
    match = PACKAGE_VERSION_RE.match(line)
    if not match:
        return line, None
    return f"{match['pre']}\x00{match['post']}", match["ver"]


def validate_props_change(base: str, head: str) -> str | None:
    """O Directory.Packages.props é MSBuild (pode conter targets). Comparado o arquivo da base de mesclagem com o do PR,
    só se aceita: (1) linhas <PackageVersion> estritas (STRICT_PACKAGE_VERSION_RE) acrescentadas, removidas ou com a
    versão trocada, desde que dentro de um <ItemGroup> que já existia; (2) troca do valor de Version em linha
    <PackageVersion> já existente de outro formato (ex.: com Condition), sem mexer no resto da linha. Retirando as
    linhas estritas dos dois arquivos, o restante (ItemGroup, Import, Target, PropertyGroup, comentários) tem de ser igual."""
    if not isinstance(base, str) or not isinstance(head, str):
        return "conteúdo do Directory.Packages.props indisponível"
    base_lines = [line.rstrip("\r") for line in base.split("\n")]
    head_lines = [line.rstrip("\r") for line in head.split("\n")]

    base_rest = [_loose_normalize(line) for line in base_lines if not STRICT_PACKAGE_VERSION_RE.fullmatch(line)]
    head_rest_raw = [line for line in head_lines if not STRICT_PACKAGE_VERSION_RE.fullmatch(line)]
    head_rest = [_loose_normalize(line) for line in head_rest_raw]
    if [n for n, _ in base_rest] != [n for n, _ in head_rest]:
        return "o Directory.Packages.props mudou algo além de linhas <PackageVersion> simples ou do valor de Version"
    for (_, old_ver), (_, new_ver) in zip(base_rest, head_rest):
        if new_ver is not None and new_ver != old_ver and not VERSION_RE.fullmatch(new_ver):
            return "versão fora do formato aceito no Directory.Packages.props"

    depth = 0
    for line in head_lines:
        if ITEMGROUP_OPEN_RE.fullmatch(line):
            depth += 1
        elif ITEMGROUP_CLOSE_RE.fullmatch(line):
            depth = max(0, depth - 1)
        elif STRICT_PACKAGE_VERSION_RE.fullmatch(line) and depth == 0:
            return "linha <PackageVersion> fora de um <ItemGroup> existente"
    return None


def evaluate_files(files: Any) -> str | None:
    """Só Directory.Packages.props e packages.lock.json podem mudar (o conteúdo do props é validado à parte)."""
    if not isinstance(files, list) or not files:
        return "lista de arquivos do PR ausente"
    if len(files) > MAX_FILES:
        return f"PR com mais de {MAX_FILES} arquivos"
    for item in files:
        if not isinstance(item, dict):
            return "resposta inesperada da API"
        name = item.get("filename")
        if not safe_relative_path(name):
            return "o PR altera arquivo com caminho fora do padrão"
        if item.get("status") != "modified" or item.get("previous_filename") is not None:
            return "o PR adiciona, remove ou renomeia arquivo (só modificação é aceita)"
        if PurePosixPath(name).name not in (PROPS_NAME, LOCKFILE_NAME):
            return "o PR altera arquivo diferente de Directory.Packages.props e packages.lock.json"
    return None


def props_paths(files: list[dict[str, Any]]) -> list[str]:
    """Caminhos dos Directory.Packages.props alterados (a lista já passou por evaluate_files)."""
    return [f["filename"] for f in files if PurePosixPath(f["filename"]).name == PROPS_NAME]


def validate_lockfile(rel: Any, data: bytes) -> str | None:
    """Valida um lockfile vindo do artefato (dado não confiável)."""
    if not safe_relative_path(rel) or PurePosixPath(rel).name != LOCKFILE_NAME:
        return "caminho de lockfile inválido"
    if len(data) > MAX_LOCKFILE_BYTES:
        return "lockfile grande demais"
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "lockfile não é JSON válido"
    if not isinstance(doc, dict) or doc.get("version") not in (1, 2) or not isinstance(doc.get("dependencies"), dict):
        return "lockfile fora do formato do NuGet (version/dependencies)"
    return None


# ----------------------------------------------------------------------------------------------------------------------
# Efeitos: arquivos, git, API
# ----------------------------------------------------------------------------------------------------------------------


def _write_output(name: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path and "\n" not in value and "\r" not in value:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")


def _summary(text: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")


def _gh_lines(args: list[str]) -> list[Any]:
    out = subprocess.run(["gh", *args], check=True, capture_output=True, text=True, timeout=120).stdout
    return [json.loads(line) for line in out.splitlines() if line.strip()]


MAX_PROPS_BYTES = 1024 * 1024


def _gh_raw(path: str, ref: str, repo: str) -> str:
    out = subprocess.run(
        ["gh", "api", "-H", "Accept: application/vnd.github.raw", f"repos/{repo}/contents/{path}?ref={ref}"],
        check=True, capture_output=True, timeout=120,
    ).stdout  # fmt: skip
    if len(out) > MAX_PROPS_BYTES:
        raise ValueError("Directory.Packages.props grande demais")
    return out.decode("utf-8")


def _check_props(repo: str, pr: dict[str, Any], paths: list[str]) -> str | None:
    """Compara cada Directory.Packages.props do PR com o da base de mesclagem (o diff do PR é contra ela)."""
    if not paths:
        return None
    base_sha, head_sha = pr["base"]["sha"], pr["head"]["sha"]
    if not SHA_RE.fullmatch(str(base_sha)):
        return "SHA da base inválido"
    merge_base = _gh_lines(["api", "--jq", ".merge_base_commit.sha | @json", f"repos/{repo}/compare/{base_sha}...{head_sha}"])[0]
    if not isinstance(merge_base, str) or not SHA_RE.fullmatch(merge_base):
        return "base de mesclagem inválida"
    for path in paths:
        error = validate_props_change(_gh_raw(path, merge_base, repo), _gh_raw(path, head_sha, repo))
        if error:
            return error
    return None


def cmd_avaliar() -> int:
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    number = os.environ.get("PR_NUMBER", "")
    base_branch = os.environ.get("BASE_BRANCH", "")
    if not re.fullmatch(r"\d{1,9}", number) or not BASE_BRANCH_RE.fullmatch(base_branch) or "/" not in repo:
        print("::error::Entradas inválidas (PR_NUMBER, BASE_BRANCH ou GITHUB_REPOSITORY).")
        return 2
    try:
        pr = _gh_lines(["api", "--jq", ". | @json", f"repos/{repo}/pulls/{number}"])[0]
        files = _gh_lines(["api", "--paginate", "--jq", ".[] | @json", f"repos/{repo}/pulls/{number}/files?per_page=100"])
    except (OSError, IndexError, subprocess.SubprocessError, ValueError):
        print("::error::Não foi possível consultar o PR pela API do GitHub (falha fechada).")
        return 2

    reason = evaluate_pull_request(pr, repo, base_branch) or evaluate_files(files)
    if reason is None:
        try:
            reason = _check_props(repo, pr, props_paths(files))
        except (OSError, KeyError, subprocess.SubprocessError, ValueError):
            print("::error::Não foi possível ler o Directory.Packages.props pela API do GitHub (falha fechada).")
            return 2
    _write_output("qualifica", "false" if reason else "true")
    if reason:
        print(f"::notice::PR não qualificado para regenerar lockfiles: {reason}.")
        _summary(f"### Lockfiles do Dependabot: PR não qualificado\n\nMotivo: {reason}. Nada foi executado.")
        return 0
    _write_output("head-sha", pr["head"]["sha"])
    _write_output("head-ref", pr["head"]["ref"])
    _summary("### Lockfiles do Dependabot: PR qualificado\n\nAutor Dependabot, mesmo repositório, só versões e lockfiles.")
    return 0


def find_lockfiles(root: Path) -> list[Path]:
    """packages.lock.json regulares (sem symlink) sob root, fora de .git/obj/bin/node_modules; caminhos relativos."""
    found: list[Path] = []
    for current, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if d not in PRUNED_DIRS and not os.path.islink(os.path.join(current, d))]
        for name in names:
            full = Path(current) / name
            if name == LOCKFILE_NAME and full.is_file() and not full.is_symlink():
                found.append(full.relative_to(root))
    return sorted(found)


def cmd_coletar() -> int:
    out = os.environ.get("LOCKFILES_OUT", "")
    if not out:
        print("::error::LOCKFILES_OUT é obrigatório.")
        return 2
    root, out_dir = Path.cwd(), Path(out)
    count = 0
    for rel in find_lockfiles(root):
        posix = rel.as_posix()
        if not safe_relative_path(posix) or (root / rel).stat().st_size > MAX_LOCKFILE_BYTES or count >= MAX_LOCKFILES:
            print("::warning::Lockfile ignorado (caminho fora do padrão, grande demais ou excesso).")
            continue
        target = out_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((root / rel).read_bytes())
        count += 1
    print(f"{count} lockfile(s) coletado(s).")
    return 0


def _git(args: list[str], *, env: dict[str, str] | None = None) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True, env=env, timeout=120).stdout


def _inside_workspace(root: Path, rel: str) -> bool:
    """O destino (e cada pasta do caminho) não pode ser symlink nem escapar do workspace."""
    current = root
    for part in rel.split("/")[:-1]:
        current = current / part
        if current.is_symlink() or not current.is_dir():
            return False
    target = root / rel
    return not target.is_symlink() and target.resolve().is_relative_to(root.resolve())


def _has_project(directory: Path) -> bool:
    return any(directory.glob("*.csproj")) or any(directory.glob("*.fsproj")) or any(directory.glob("*.vbproj"))


def stage_lockfiles(source: Path, root: Path) -> tuple[list[str] | None, str | None]:
    """Valida TODO o artefato e só então grava (tudo ou nada). Retorna (caminhos gravados, erro)."""
    items: list[tuple[str, bytes]] = []
    for current, dirs, names in os.walk(source, followlinks=False):
        if any(os.path.islink(os.path.join(current, d)) for d in dirs):
            return None, "artefato contém link simbólico"
        for name in names:
            full = Path(current) / name
            if full.is_symlink() or not full.is_file():
                return None, "artefato contém item que não é arquivo regular"
            rel = full.relative_to(source).as_posix()
            if len(items) >= MAX_LOCKFILES:
                return None, "artefato com lockfiles demais"
            data = full.read_bytes() if full.stat().st_size <= MAX_LOCKFILE_BYTES else b"x" * (MAX_LOCKFILE_BYTES + 1)
            error = validate_lockfile(rel, data)
            if error:
                return None, error
            if not _inside_workspace(root, rel) or not _has_project(root / Path(rel).parent):
                return None, "lockfile fora de uma pasta de projeto do repositório"
            items.append((rel, data))
    written: list[str] = []
    for rel, data in items:
        target = root / rel
        tmp = target.with_name(target.name + ".tmp")
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
        written.append(rel)
    return written, None


def cmd_aplicar() -> int:
    source, ref, token = os.environ.get("LOCKFILES_IN", ""), os.environ.get("HEAD_REF", ""), os.environ.get("GH_TOKEN", "")
    if not source or not token or not valid_branch(ref):
        print("::error::Entradas inválidas (LOCKFILES_IN, HEAD_REF ou GH_TOKEN).")
        return 2
    root = Path.cwd()
    written, error = stage_lockfiles(Path(source), root)
    if error or written is None:
        print(f"::error::Artefato de lockfiles recusado: {error}.")
        return 1

    # Só os lockfiles gravados entram no índice, por caminho explícito; qualquer outra coisa no índice aborta.
    try:
        _git(["add", "--", *written])
        staged = [p for p in _git(["diff", "--cached", "--name-only", "-z"]).split("\x00") if p]
        if not set(staged) <= set(written):
            print("::error::O índice do git tem arquivo além dos lockfiles; abortando.")
            return 1
        if not staged:
            print("Lockfiles já estão atualizados; nada a commitar.")
            _summary("### Lockfiles do Dependabot\n\nJá atualizados: nenhum commit.")
            _write_output("enviado", "false")
            return 0
        message = (
            "deps: regenera packages.lock.json (dotnet restore --force-evaluate)\n\n"
            "Commit automático do tec-workflows (dependabot-lockfiles). [dependabot skip]"
        )
        _git(
            [
                "-c", "user.name=github-actions[bot]",
                "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                "commit", "--no-gpg-sign", "-m", message,
            ]
        )  # fmt: skip
        # Credencial só no ambiente do push (não vai para argumento de linha de comando nem para .git/config)
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env = {
            **os.environ,
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
            "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
        }
        # Sem --force: se o Dependabot moveu o ramo, o push é recusado (não fast-forward) e a próxima execução refaz
        _git(["push", "origin", f"HEAD:refs/heads/{ref}"], env=env)
    except subprocess.CalledProcessError as exc:
        print(f"::error::Falha no git ({exc.cmd[1] if len(exc.cmd) > 1 else '?'}, código {exc.returncode}).")
        return 1
    except (OSError, subprocess.SubprocessError):
        print("::error::Falha ao executar o git.")
        return 1
    _write_output("enviado", "true")
    _summary("### Lockfiles do Dependabot: commit enviado\n\n" + "\n".join(f"- `{p}`" for p in staged))
    print(f"{len(staged)} lockfile(s) commitado(s) e enviado(s).")
    return 0


COMMANDS = {"avaliar": cmd_avaliar, "coletar": cmd_coletar, "aplicar": cmd_aplicar}


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in COMMANDS:
        print(f"uso: dependabot_lockfiles.py {{{'|'.join(COMMANDS)}}}", file=sys.stderr)
        return 2
    return COMMANDS[argv[1]]()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
