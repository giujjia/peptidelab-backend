import gzip
import logging
import os
import re
import shutil
import sys
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Callable, List, Sequence

NETWORK_TIMEOUT = 120
BASE_URL = "https://ftp.ncbi.nlm.nih.gov/refseq/H_sapiens/mRNA_Prot/"


def setup_builder_logging(log_file: str) -> None:
    os.makedirs(os.path.dirname(log_file), exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.FileHandler(log_file, mode="w", encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )


def fetch_matching_files(pattern: re.Pattern, base_url: str = BASE_URL) -> List[str]:
    logging.info("Consultando indice FTP em %s", base_url)
    with urllib.request.urlopen(base_url, timeout=NETWORK_TIMEOUT) as response:
        html = response.read().decode("utf-8", errors="replace")
    unique = list(dict.fromkeys(pattern.findall(html)))
    logging.info("Encontrados %d arquivo(s) no indice", len(unique))
    return unique


def get_remote_last_modified(url: str) -> datetime:
    req = urllib.request.Request(url, method="HEAD")
    with urllib.request.urlopen(req, timeout=NETWORK_TIMEOUT) as response:
        last_mod = response.headers.get("Last-Modified")
        if not last_mod:
            return datetime.fromtimestamp(0)
        return datetime.strptime(last_mod, "%a, %d %b %Y %H:%M:%S %Z")


def download_file_if_needed(
    filename: str,
    dest_dir: str,
    base_url: str = BASE_URL,
    last_modified_fn: Callable[[str], datetime] = get_remote_last_modified,
) -> str:
    os.makedirs(dest_dir, exist_ok=True)
    local_path = os.path.join(dest_dir, filename)
    remote_url = urllib.parse.urljoin(base_url, filename)

    try:
        remote_date = last_modified_fn(remote_url)
    except Exception as exc:
        logging.warning("Nao foi possivel obter Last-Modified de %s: %s", remote_url, exc)
        remote_date = datetime.max

    if os.path.exists(local_path):
        local_mtime = datetime.fromtimestamp(os.path.getmtime(local_path))
        if local_mtime >= remote_date:
            logging.info("Arquivo %s ja esta atualizado", filename)
            return local_path

    logging.info("Baixando %s...", filename)
    try:
        with urllib.request.urlopen(remote_url, timeout=NETWORK_TIMEOUT) as resp, open(local_path, "wb") as out:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
        if remote_date != datetime.max:
            ts = remote_date.timestamp()
            os.utime(local_path, (ts, ts))
        logging.info("Download concluido de %s", filename)
    except Exception as exc:
        logging.error("Erro ao baixar %s: %s", filename, exc)
        if os.path.exists(local_path):
            os.remove(local_path)
        raise RuntimeError(f"Download falhou: {filename}") from exc
    return local_path


def concatenate_filtered_fasta(file_paths: List[str], output_file: str, prefixes: Sequence[str]) -> None:
    logging.info("Concatenando %d arquivo(s) em %s", len(file_paths), output_file)
    count_sequences = 0
    prefix_tuple = tuple(prefixes)
    with open(output_file, "w", encoding="utf-8") as out_f:
        for gz_path in file_paths:
            try:
                keep = False
                with gzip.open(gz_path, "rt", encoding="utf-8", errors="replace") as gz_f:
                    for line in gz_f:
                        if line.startswith(">"):
                            header = line[1:].strip().split()[0]
                            if header.startswith(prefix_tuple):
                                keep = True
                                count_sequences += 1
                                out_f.write(line)
                            else:
                                keep = False
                        elif keep:
                            out_f.write(line)
                logging.info("Arquivo %s concatenado", os.path.basename(gz_path))
            except Exception as exc:
                logging.error("Erro ao concatenar arquivo %s: %s", os.path.basename(gz_path), exc)
                raise RuntimeError(f"Concatenacao falhou: {os.path.basename(gz_path)}") from exc
    logging.info("Concatenacao concluida: %d arquivo(s), %d sequencia(s)", len(file_paths), count_sequences)


def cleanup_dir(path: str) -> None:
    if os.path.exists(path):
        logging.info("Limpando diretorio temporario: %s", path)
        shutil.rmtree(path, ignore_errors=True)
