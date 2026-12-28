"""Extrator de imagens, GIFs, animações e vídeos de jogos.

A pasta "origem" contém vários jogos: cada subpasta dela é um jogo. O programa
entra em cada jogo, vasculha suas subpastas e arquivos compilados, e salva o
que achar numa pasta própria dentro de "saida", com o nome do jogo.
(Se a "origem" não tiver subpastas, ela mesma é tratada como um único jogo.)

Dentro da pasta de cada jogo, nomes repetidos ganham um número (Gate.png,
Gate_1.png...) e arquivos idênticos não são salvos duas vezes.

Reconhece automaticamente:
  - Imagens/animações/vídeos soltos nas pastas
  - RPG Maker MV/MZ  (.png_, .rpgmvp)
  - Ren'Py           (.rpa)
  - NW.js / Electron (.asar)   -> jogos em HTML/JS empacotados
  - Unity            (.assets, .bundle, .unity3d, resources.assets...)
                      precisa da biblioteca UnityPy (instalada sozinha)

Não extrai de dentro de pacotes do Godot (.pck) nem do GameMaker (data.win):
esses são apenas avisados no relatório, com a ferramenta indicada.

Pega só o que tem imagem: fotos, sprites, GIF, APNG, e vídeos (mp4, webm...).
Áudio puro é ignorado; um .mp4 só com som também.

Uso no terminal:
    python extrator.py                 (lê config.toml, ao lado do programa)
    python extrator.py outro.toml

Requer Python 3.11 ou mais novo.
"""
import hashlib
import io
import os
import pickle
import shutil
import struct
import subprocess
import sys
import zlib
from pathlib import Path, PurePosixPath

try:
    import tomllib
except ModuleNotFoundError:
    sys.exit("Este programa precisa do Python 3.11 ou mais novo.")

# --- O que queremos guardar -------------------------------------------------
IMAGENS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tga", ".dds",
           ".apng", ".avif", ".tiff", ".gif"}
VIDEOS = {".mp4", ".m4v", ".webm", ".mov", ".mkv", ".avi", ".ogv", ".gifv"}
QUEREMOS = IMAGENS | VIDEOS

RPGM = {".png_", ".rpgmvp"}
INICIO_PNG = bytes.fromhex("89504e470d0a1a0a0000000d49484452")
FIM_PNG = bytes.fromhex("49454e44ae426082")

MARCAS_UNITY = {".assets", ".bundle", ".unity3d"}
FFPROBE = shutil.which("ffprobe")


# --- Conversão RPG Maker ----------------------------------------------------
def restaurar_rpgm(dados):
    if dados[:5] != b"RPGMV":
        raise ValueError("não é imagem protegida do RPG Maker")
    if not dados.endswith(FIM_PNG):
        raise ValueError("arquivo incompleto ou corrompido")
    return INICIO_PNG + dados[32:]


# --- Ren'Py (.rpa) ----------------------------------------------------------
_SEGUROS = {"bytes", "bytearray", "str", "list", "tuple", "dict", "int", "encode"}


class _IndexUnpickler(pickle.Unpickler):
    """Lê só o índice do .rpa; deixa reconstruir dados simples (bytes, listas),
    mas bloqueia qualquer código embutido."""
    def find_class(self, module, name):
        if name in _SEGUROS and module in ("__builtin__", "builtins", "_codecs"):
            import importlib
            mod = "builtins" if module == "__builtin__" else module
            return getattr(importlib.import_module(mod), name)
        raise pickle.UnpicklingError(f"conteúdo não confiável: {module}.{name}")


def extrair_rpa(caminho):
    with open(caminho, "rb") as f:
        cabecalho = f.readline().split()
        if not cabecalho:
            raise ValueError("arquivo .rpa vazio")
        versao = cabecalho[0]
        if versao in (b"RPA-3.0", b"RPA-3.2"):
            pos = 2 if versao == b"RPA-3.2" else 1
            offset = int(cabecalho[pos], 16)
            chave = int(cabecalho[pos + 1], 16)
        elif versao == b"RPA-2.0":
            offset = int(cabecalho[1], 16)
            chave = 0
        else:
            raise ValueError(f"versão .rpa não suportada ({versao!r})")
        f.seek(offset)
        indice = _IndexUnpickler(
            io.BytesIO(zlib.decompress(f.read())), encoding="latin1"
        ).load()
        for nome, partes in indice.items():
            if isinstance(nome, bytes):
                nome = nome.decode("utf-8", "replace")
            if PurePosixPath(nome).suffix.lower() not in QUEREMOS:
                continue
            dados = bytearray()
            for parte in partes:
                off, tam = parte[0], parte[1]
                prefixo = parte[2] if len(parte) > 2 else b""
                if isinstance(prefixo, str):
                    prefixo = prefixo.encode("latin1")
                if chave:
                    off ^= chave
                    tam ^= chave
                f.seek(off)
                dados += prefixo + f.read(tam - len(prefixo))
            yield nome, bytes(dados)


# --- NW.js / Electron (.asar) ----------------------------------------------
def extrair_asar(caminho):
    import json
    with open(caminho, "rb") as f:
        u = struct.unpack("<4I", f.read(16))
        base = 8 + u[1]
        indice = json.loads(f.read(u[3]))

        def andar(no, prefixo=""):
            for nome, filho in no.get("files", {}).items():
                caminho_interno = f"{prefixo}/{nome}" if prefixo else nome
                if "files" in filho:
                    yield from andar(filho, caminho_interno)
                elif PurePosixPath(nome).suffix.lower() in QUEREMOS:
                    yield caminho_interno, filho

        for nome, entrada in andar(indice):
            if entrada.get("unpacked"):
                externo = Path(str(caminho) + ".unpacked") / nome
                if externo.is_file():
                    yield nome, externo.read_bytes()
                continue
            f.seek(base + int(entrada["offset"]))
            yield nome, f.read(entrada["size"])


# --- Unity (precisa de UnityPy) --------------------------------------------
_unitypy = None


def _carregar_unitypy():
    global _unitypy
    if _unitypy is None:
        try:
            import UnityPy
        except ImportError:
            print("Instalando UnityPy (uma vez só)...")
            subprocess.run(
                [sys.executable, "-m", "pip", "install", "UnityPy"], check=True
            )
            import UnityPy
        _unitypy = UnityPy
    return _unitypy


def extrair_unity(pasta):
    UnityPy = _carregar_unitypy()
    ambiente = UnityPy.load(str(pasta))
    for obj in ambiente.objects:
        if obj.type.name not in ("Texture2D", "Sprite"):
            continue
        try:
            dado = obj.read()
            imagem = dado.image
            if imagem is None:
                continue
            nome = getattr(dado, "m_Name", "") or getattr(dado, "name", "") or "textura"
            buf = io.BytesIO()
            imagem.save(buf, "PNG")
            yield nome, ".png", buf.getvalue()
        except Exception:
            continue  # um objeto quebrado não derruba o resto


# --- Salvar com nome único e sem duplicar conteúdo -------------------------
def salvar(saida, nome, ext, dados, estado):
    h = hashlib.sha1(dados).digest()
    if h in estado["hashes"]:
        estado["duplicados"] += 1
        return None
    stem = PurePosixPath(nome).stem or "imagem"
    stem = "".join(c for c in stem if c not in '<>:"/\\|?*').strip() or "imagem"
    destino = saida / f"{stem}{ext}"
    numero = 0
    while destino.name.lower() in estado["nomes"] or (
        destino.exists() and destino.read_bytes() != dados
    ):
        numero += 1
        destino = saida / f"{stem}_{numero}{ext}"
    saida.mkdir(parents=True, exist_ok=True)
    destino.write_bytes(dados)
    estado["hashes"].add(h)
    estado["nomes"].add(destino.name.lower())
    return destino


def tem_imagem(caminho):
    """Para vídeos: confirma que há faixa de vídeo (ignora .mp4 só de áudio)."""
    if caminho.suffix.lower() not in VIDEOS:
        return True
    if not FFPROBE:
        return True  # sem ffprobe, assume que tem imagem
    r = subprocess.run(
        [FFPROBE, "-v", "error", "-select_streams", "v",
         "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(caminho)],
        capture_output=True, text=True,
    )
    return "video" in r.stdout


# --- Configuração -----------------------------------------------------------
def ler_config(caminho):
    try:
        config = tomllib.loads(caminho.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        sys.exit(f"Arquivo de configuração não encontrado: {caminho}")
    except (OSError, UnicodeDecodeError) as erro:
        sys.exit(f"Não foi possível ler {caminho}: {erro}")
    except tomllib.TOMLDecodeError as erro:
        sys.exit(
            f"Erro em {caminho}: {erro}\n"
            "Escreva os endereços entre aspas simples, por exemplo:\n"
            "origem = 'C:\\MeuJogo'"
        )
    origem = config.get("origem")
    saida = config.get("saida", "output")
    for nome, valor in (("origem", origem), ("saida", saida)):
        if not isinstance(valor, str) or not valor.strip():
            sys.exit(f'Preencha "{nome}" em {caminho}')
    base = caminho.parent
    return tuple(
        (base / Path(valor.strip()).expanduser()).resolve()
        for valor in (origem, saida)
    )


# --- Processa um jogo -------------------------------------------------------
def nome_pasta_seguro(nome):
    nome = "".join(c for c in nome if c not in '<>:"/\\|?*').rstrip(" .")
    return nome or "jogo"


def processar_jogo(raiz, saida_jogo):
    """Extrai tudo de um jogo (raiz) para a sua pasta (saida_jogo)."""
    estado = {"hashes": set(), "nomes": set(), "duplicados": 0}
    contagem, falhas, avisos = {}, [], set()
    pastas_unity = set()

    def registrar(fonte, nome, ext, dados):
        if salvar(saida_jogo, nome, ext, dados, estado):
            contagem[fonte] = contagem.get(fonte, 0) + 1

    for pasta, subpastas, nomes in os.walk(raiz):
        subpastas.sort()
        p = Path(pasta)
        if saida_jogo == p or saida_jogo in p.parents:
            continue  # não revasculha a própria saída
        for nome in sorted(nomes):
            arquivo = p / nome
            ext = arquivo.suffix.lower()
            try:
                if ext in RPGM:
                    registrar("RPG Maker", arquivo.stem,
                              ".png", restaurar_rpgm(arquivo.read_bytes()))
                elif ext == ".rpa":
                    for n, d in extrair_rpa(arquivo):
                        registrar("Ren'Py", n, PurePosixPath(n).suffix.lower(), d)
                elif ext == ".asar":
                    for n, d in extrair_asar(arquivo):
                        registrar("Electron/NW.js", n,
                                  PurePosixPath(n).suffix.lower(), d)
                elif ext in MARCAS_UNITY or nome.lower().startswith("globalgamemanagers"):
                    pastas_unity.add(p)
                elif ext == ".pck":
                    avisos.add("Godot (.pck): use o Godot RE Tools (GDRE)")
                elif nome.lower() == "data.win":
                    avisos.add("GameMaker (data.win): use o UndertaleModTool")
                elif ext in QUEREMOS:
                    if tem_imagem(arquivo):
                        registrar("Soltos", arquivo.stem, ext, arquivo.read_bytes())
            except Exception as erro:
                falhas.append((arquivo.relative_to(raiz), erro))

    # Unity: carrega cada pasta de dados só uma vez (a mais alta de cada ramo)
    topo = {d for d in pastas_unity
            if not any(pai in pastas_unity for pai in d.parents)}
    for pasta in sorted(topo):
        try:
            for nome, ext, dados in extrair_unity(pasta):
                registrar("Unity", nome, ext, dados)
        except Exception as erro:
            falhas.append((pasta.relative_to(raiz), erro))

    return contagem, estado["duplicados"], avisos, falhas


# --- Programa principal -----------------------------------------------------
def main():
    caminho = (
        Path(sys.argv[1]).resolve() if len(sys.argv) > 1
        else Path(__file__).resolve().parent / "config.toml"
    )
    origem, saida = ler_config(caminho)
    if not origem.is_dir():
        sys.exit(f'Pasta não encontrada: {origem}\nConfira "origem" em {caminho}')

    # Cada subpasta da origem é um jogo. Sem subpastas, a própria origem é o jogo.
    jogos = [d for d in sorted(origem.iterdir())
             if d.is_dir() and d != saida and saida not in d.parents]
    uma_so = not jogos
    if uma_so:
        jogos = [origem]

    total_geral = 0
    print(f"{len(jogos)} jogo(s) encontrado(s). Saída: {saida}\n")
    for jogo in jogos:
        nome_jogo = origem.name if uma_so else jogo.name
        saida_jogo = saida / nome_pasta_seguro(nome_jogo)
        contagem, duplicados, avisos, falhas = processar_jogo(jogo, saida_jogo)
        total = sum(contagem.values())
        total_geral += total

        if total:
            partes = ", ".join(f"{f}: {q}" for f, q in sorted(contagem.items()))
            print(f"[{nome_jogo}] {total} arquivo(s) ({partes})")
        else:
            print(f"[{nome_jogo}] nada encontrado")
        if duplicados:
            print(f"    (ignorados {duplicados} repetidos idênticos)")
        for aviso in sorted(avisos):
            print(f"    detectado, não extraído -> {aviso}")
        for rel, erro in falhas:
            print(f"    erro em {rel}: {erro}")

    print(f"\nTotal geral: {total_geral} arquivo(s) em {saida}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
