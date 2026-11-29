#!/usr/bin/env python3
"""SID Jukebox radio : joue des morceaux de la HVSC au hasard en continu sur un serveur Icecast (Ogg Vorbis).

Chaîne : jukebox.db (tirage) -> sidplayfp (émulation, PCM) -> silence ? -> oggenc (un flux Ogg par morceau,
titre/compositeur dans les commentaires) -> Icecast (une seule connexion source, flux Ogg chaînés, envoi au
rythme du temps réel d'après les granulepos).

Bibliothèque standard seulement. Le mot de passe source d'Icecast se lit dans un fichier (--password-file) ou
dans la variable ICECAST_PASSWORD, jamais en argument.

Exemple : python3 radio.py --root C64Music --host 127.0.0.1 --port 8888 --mount /sid --password-file ~/.icecast_source
"""
import argparse
import base64
import concurrent.futures
import os
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time

RATE = 44100
CHANNELS = 2
BYTES_PER_SEC = RATE * CHANNELS * 2
SILENCE_PEAK = 64          # crête 16 bits en dessous de laquelle on considère le son comme muet
LEAD = 3.0                 # secondes d'avance envoyées à Icecast (absorbe le démarrage du morceau suivant)


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


# --- Tirage -------------------------------------------------------------------------------------------------

def pick(db, c64_only):
    where = "compatible=1" if c64_only else "coalesce(reject,'') NOT LIKE 'known_bad%'"
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return con.execute(
            "SELECT id, path, title, author, released, start_song, seconds FROM tunes "
            f"WHERE {where} ORDER BY RANDOM() LIMIT 1").fetchone()
    finally:
        con.close()


# --- Encodage d'un morceau ----------------------------------------------------------------------------------

def peak(buf):
    n = len(buf) // 2
    if n == 0:
        return 0
    s = struct.unpack(f"<{n}h", buf[:n * 2])
    return max(max(s), -min(s))


def encode(args, tune):
    """Renvoie un itérateur sur les pages Ogg du morceau, ou None si le morceau est muet / injouable."""
    tid, path, title, author, released, song, secs = tune
    secs = min(secs or args.default_seconds, args.max_seconds)
    full = os.path.join(args.root, path)
    sid = subprocess.Popen(
        ["sidplayfp", "-q", "-s", f"-f{RATE}", f"-o{song or 1}", f"-t{secs:.0f}", "-w-", full],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    hdr = sid.stdout.read(44)                       # en-tête WAV (longueur fausse : sortie non adressable)
    probe = b""
    want = BYTES_PER_SEC * args.silence_check
    while len(probe) < want:
        chunk = sid.stdout.read(want - len(probe))
        if not chunk:
            break
        probe += chunk
    if len(hdr) < 44 or len(probe) < BYTES_PER_SEC or peak(probe) < SILENCE_PEAK:
        sid.kill()
        sid.wait()
        return None
    tags = ["-t", title or os.path.basename(path), "-a", author or "?"]
    if released:
        tags += ["-d", released]
    tags += ["-c", f"COMMENT=HVSC {path} #{song or 1}", "-c", f"HVSC_ID={tid}"]
    enc = subprocess.Popen(
        ["oggenc", "-Q", "-r", "-B16", f"-C{CHANNELS}", f"-R{RATE}", f"-q{args.quality}"] + tags + ["-o", "-", "-"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def feed():
        try:
            enc.stdin.write(probe)
            while True:
                chunk = sid.stdout.read(65536)
                if not chunk:
                    break
                enc.stdin.write(chunk)
        except (BrokenPipeError, ValueError):
            pass
        finally:
            sid.stdout.close()
            sid.wait()
            try:
                enc.stdin.close()
            except BrokenPipeError:
                pass

    threading.Thread(target=feed, daemon=True).start()
    return ogg_pages(enc)


def ogg_pages(proc):
    f = proc.stdout
    try:
        while True:
            head = f.read(27)
            if len(head) < 27:
                return
            if head[:4] != b"OggS":
                raise IOError("flux Ogg désynchronisé")
            nseg = head[26]
            table = f.read(nseg)
            body = f.read(sum(table))
            gran = struct.unpack("<q", head[6:14])[0]
            yield head + table + body, gran
    finally:
        f.close()
        proc.kill()
        proc.wait()


# --- Connexion source Icecast -------------------------------------------------------------------------------

def connect(args, password):
    s = socket.create_connection((args.host, args.port), timeout=10)
    auth = base64.b64encode(f"source:{password}".encode()).decode()
    req = (f"PUT {args.mount} HTTP/1.1\r\n"
           f"Host: {args.host}:{args.port}\r\n"
           f"Authorization: Basic {auth}\r\n"
           "User-Agent: sid-jukebox-radio/1.0\r\n"
           "Content-Type: application/ogg\r\n"
           f"Ice-Name: {args.name}\r\n"
           f"Ice-Description: {args.description}\r\n"
           f"Ice-Url: {args.url}\r\n"
           "Ice-Genre: Chiptune\r\n"
           f"Ice-Public: {1 if args.public else 0}\r\n"
           "Expect: 100-continue\r\n"
           "\r\n")
    s.sendall(req.encode())
    resp = b""
    while b"\r\n\r\n" not in resp:
        chunk = s.recv(1024)
        if not chunk:
            break
        resp += chunk
    status = resp.split(b"\r\n", 1)[0].decode(errors="replace")
    parts = status.split()
    if len(parts) < 2 or parts[1] not in ("100", "200"):
        s.close()
        raise IOError(f"Icecast refuse la source : {status or 'pas de réponse'}")
    s.settimeout(30)
    return s


def now_playing(args, tune):
    if not args.now_playing:
        return
    tid, path, title, author, released, song, _ = tune
    tmp = args.now_playing + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(f"{tid}|{title or ''}|{author or ''}|{released or ''}|{path}|{song or 1}\n")
    os.replace(tmp, args.now_playing)


def prepare(args):
    """Tire des morceaux jusqu'à en trouver un jouable ; renvoie (morceau, pages) prêt à diffuser."""
    while True:
        tune = pick(args.db, args.c64_only)
        if tune is None:
            raise SystemExit("base vide")
        pages = encode(args, tune)
        if pages is not None:
            return tune, pages
        log(f"ignoré (muet ou injouable) : {tune[0]} {tune[1]}")


def run(args, password, state):
    # Le morceau suivant se prépare (tirage, test de silence) pendant que le précédent est diffusé, et la connexion
    # n'est ouverte qu'une fois le premier morceau prêt : Icecast coupe une source muette au bout de 10 s.
    if "next" not in state:
        state["next"] = state["pool"].submit(prepare, args)
    tune, pages = state["next"].result()
    sock = connect(args, password)
    log(f"connecté à {args.host}:{args.port}{args.mount}")
    state["wait"] = 5
    t0 = time.monotonic()
    base = 0                                         # échantillons des morceaux déjà envoyés
    while True:
        state["next"] = state["pool"].submit(prepare, args)
        log(f"joue {tune[0]} « {tune[2]} » ({tune[3]}) #{tune[5] or 1}")
        now_playing(args, tune)
        last = 0
        try:
            for page, gran in pages:
                if gran >= 0:
                    last = gran
                    delay = t0 + (base + gran) / RATE - LEAD - time.monotonic()
                    if delay > 0:
                        time.sleep(delay)
                sock.sendall(page)
        finally:
            pages.close()
        base += last
        # Si l'encodage a pris du retard (machine chargée), on recale l'horloge plutôt que d'envoyer en rafale.
        if t0 + base / RATE < time.monotonic():
            log("retard : le morceau suivant n'était pas prêt à temps")
            t0 = time.monotonic() - base / RATE
        tune, pages = state["next"].result()


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", default="jukebox.db")
    p.add_argument("--root", default="C64Music", help="dossier C64Music de la HVSC")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--mount", default="/sid.ogg")
    p.add_argument("--password-file", help="fichier contenant le mot de passe source (sinon $ICECAST_PASSWORD)")
    p.add_argument("--quality", type=float, default=4, help="qualité Vorbis oggenc (-1 à 10, 4 ≈ 128 kbit/s)")
    p.add_argument("--max-seconds", type=float, default=600, help="durée maximale d'un morceau")
    p.add_argument("--default-seconds", type=float, default=180, help="durée si la HVSC n'en donne pas")
    p.add_argument("--silence-check", type=int, default=8, help="secondes analysées pour écarter les morceaux muets")
    p.add_argument("--c64-only", action="store_true", help="seulement les morceaux jouables par le client C64")
    p.add_argument("--now-playing", help="fichier où écrire le morceau en cours (id|titre|auteur|année|chemin|n°)")
    p.add_argument("--name", default="SID Jukebox Radio")
    p.add_argument("--description", default="Random C64 SID music from the HVSC")
    p.add_argument("--url", default="https://sidbox.boombass.net")
    p.add_argument("--public", action="store_true", help="annoncer le flux dans l'annuaire Icecast")
    args = p.parse_args()

    if args.password_file:
        with open(os.path.expanduser(args.password_file), encoding="utf-8") as f:
            password = f.read().strip()
    else:
        password = os.environ.get("ICECAST_PASSWORD", "")
    if not password:
        sys.exit("mot de passe source manquant (--password-file ou ICECAST_PASSWORD)")

    state = {"wait": 5, "pool": concurrent.futures.ThreadPoolExecutor(1)}
    while True:
        try:
            run(args, password, state)
        except OSError as e:
            log(f"erreur : {e} ; nouvel essai dans {state['wait']} s")
            fut = state.get("next")
            if fut is not None and fut.done() and fut.exception() is not None:
                del state["next"]                    # préparation ratée : on retire au prochain essai
            time.sleep(state["wait"])
            state["wait"] = min(state["wait"] * 2, 120)


if __name__ == "__main__":
    main()
