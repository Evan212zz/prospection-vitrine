"""Vérification DNS MX (Module 5).

Vérifie qu'une adresse email possède un domaine avec des enregistrements MX
valides, condition nécessaire avant tout envoi SMTP (anti-bounce).

Fonction principale :
    verifier_mx(email) -> tuple[bool, str]

CLI :
    python -m prospection.mail.mx_check check contact@exemple.fr
    python -m prospection.mail.mx_check check-prospects --statut A_ENVOYER --limit 10
"""
from __future__ import annotations

import logging
import subprocess
import sys
from email.utils import parseaddr
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

# Console Windows : forcer UTF-8 pour les caractères accentués et symboles.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

logger = logging.getLogger("prospection.mail.mx_check")
console = Console()

# Timeout DNS (secondes) par requête et durée de vie totale de la résolution.
DNS_TIMEOUT_SEC: float = 5.0
DNS_LIFETIME_SEC: float = 6.0


# ---------------------------------------------------------------------------
# Dépendance : dnspython (filet de sécurité — déjà dans pyproject.toml)
# ---------------------------------------------------------------------------
def _ensure_dnspython() -> None:
    """Installe ``dnspython`` dans le ``.venv`` courant si l'import échoue.

    Répond à la consigne Module 5 : « installe dnspython dans .venv si absent ».
    En pratique, ``dnspython>=2.6.0`` est déjà déclaré dans ``pyproject.toml``
    et installé dans le ``.venv`` ; cette fonction n'est qu'un filet de sécurité
    pour les environnements incomplets. Elle utilise ``sys.executable`` pour
    cibler le bon interpréteur (le ``.venv``).
    """
    try:
        import dns.resolver  # noqa: F401
        return
    except ImportError:
        pass

    logger.warning("dnspython absent — installation dans %s ...", sys.executable)
    try:
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "dnspython>=2.6.0"],
            check=True,
            capture_output=True,
            timeout=120,
        )
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            "dnspython est requis pour la vérification MX. "
            f"Installation automatique échouée : {exc}. "
            "Lancez manuellement : .venv\\Scripts\\python.exe -m pip install dnspython>=2.6.0"
        ) from exc

    try:
        import dns.resolver  # noqa: F401
    except ImportError as exc:
        raise RuntimeError(
            f"dnspython toujours introuvable après installation : {exc}"
        ) from exc


# ---------------------------------------------------------------------------
# Extraction de domaine
# ---------------------------------------------------------------------------
def extraire_domaine(email: str) -> str | None:
    """Extrait le domaine (partie après ``@``) d'une adresse email.

    Gère les formats ``Nom <email@domaine>`` via :func:`email.utils.parseaddr`.
    Retourne ``None`` si l'email est vide ou mal formé (pas de ``@``, pas de
    point dans le domaine, espace présent, etc.).
    """
    if not email or not isinstance(email, str):
        return None
    _, addr = parseaddr(email.strip())
    if "@" not in addr:
        return None
    parts = addr.rsplit("@", 1)
    if len(parts) != 2:
        return None
    domaine = parts[1].strip().lower()
    if not domaine or "." not in domaine or " " in domaine:
        return None
    return domaine


# ---------------------------------------------------------------------------
# Résolveur DNS
# ---------------------------------------------------------------------------
def _resolver() -> Any:
    """Retourne un :class:`dns.resolver.Resolver` configuré (timeout court)."""
    import dns.resolver

    resolver = dns.resolver.Resolver()
    resolver.timeout = DNS_TIMEOUT_SEC
    resolver.lifetime = DNS_LIFETIME_SEC
    return resolver


# ---------------------------------------------------------------------------
# Vérification MX
# ---------------------------------------------------------------------------
def verifier_mx(email: str) -> tuple[bool, str]:
    """Vérifie la présence d'enregistrements MX valides sur le domaine de ``email``.

    Parameters
    ----------
    email : str
        Adresse email à vérifier (ex. ``contact@koralix.fr``).

    Returns
    -------
    tuple[bool, str]
        ``(ok, message)`` où ``ok`` vaut ``True`` si au moins un enregistrement
        MX valide est trouvé. ``message`` décrit le résultat (liste des MX
        triés par priorité, ou la raison de l'échec).

    Exemples
    --------
    >>> verifier_mx("contact@koralix.fr")
    (True, "MX OK pour koralix.fr : koralix-fr.mail.protection.outlook.com (prio 10)")
    >>> verifier_mx("nobody@domaine-inexistant-xyz.example")
    (False, "Domaine inexistant (NXDOMAIN) : domaine-inexistant-xyz.example")
    """
    _ensure_dnspython()
    import dns.exception
    import dns.resolver

    domaine = extraire_domaine(email)
    if not domaine:
        return (False, f"Email invalide ou domaine introuvable : {email!r}")

    try:
        resolver = _resolver()
        reponses = resolver.resolve(domaine, "MX")
        mx_list: list[tuple[int, str]] = []
        for rdata in reponses:
            exchange = str(rdata.exchange).rstrip(".")
            preference = int(rdata.preference)
            mx_list.append((preference, exchange))
        if not mx_list:
            return (False, f"Aucun enregistrement MX pour {domaine}")
        mx_list.sort(key=lambda x: x[0])
        detail = ", ".join(f"{ex} (prio {pr})" for pr, ex in mx_list[:5])
        return (True, f"MX OK pour {domaine} : {detail}")
    except dns.resolver.NoAnswer:
        return (False, f"Pas de réponse MX pour {domaine} (NoAnswer)")
    except dns.resolver.NXDOMAIN:
        return (False, f"Domaine inexistant (NXDOMAIN) : {domaine}")
    except dns.resolver.NoNameservers:
        return (False, f"Aucun serveur de noms répondant pour {domaine}")
    except dns.exception.Timeout:
        return (False, f"Timeout DNS ({DNS_TIMEOUT_SEC}s) pour {domaine}")
    except Exception as exc:  # noqa: BLE001
        return (False, f"Erreur DNS pour {domaine} : {type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# CLI Typer
# ---------------------------------------------------------------------------
app = typer.Typer(add_completion=False, help="Vérification DNS MX des emails destinataires.")


@app.command()
def check(
    email: str = typer.Argument(..., help="Adresse email à vérifier (ex. contact@koralix.fr)."),
) -> None:
    """Vérifie les enregistrements MX du domaine de l'email."""
    ok, msg = verifier_mx(email)
    couleur = "green" if ok else "red"
    console.print(f"[{couleur}]{msg}[/{couleur}]")
    raise typer.Exit(code=0 if ok else 1)


@app.command("check-prospects")
def check_prospects(
    statut: str = typer.Option(
        "A_ENVOYER", "--statut", help="Statut des prospects à vérifier (défaut : A_ENVOYER)."
    ),
    limit: int = typer.Option(
        50, "--limit", help="Nombre maximum de prospects à vérifier."
    ),
) -> None:
    """Vérifie les MX de tous les prospects dans un statut donné (lecture seule)."""
    from prospection.config import get_config
    from prospection.db import connect

    cfg = get_config()
    conn = connect(cfg.db_path)
    try:
        rows = conn.execute(
            "SELECT p.id, p.email_contact, e.nom "
            "FROM prospects p JOIN entreprises e ON e.id = p.entreprise_id "
            "WHERE p.statut = ? AND p.email_contact IS NOT NULL AND p.email_contact != '' "
            "ORDER BY p.id LIMIT ?",
            (statut, limit),
        ).fetchall()
        if not rows:
            console.print(
                f"[yellow]Aucun prospect en statut {statut} avec un email de contact.[/yellow]"
            )
            return

        table = Table(title=f"Vérification MX — {len(rows)} prospect(s) en {statut}")
        table.add_column("ID", justify="right", style="cyan", no_wrap=True)
        table.add_column("Entreprise", style="white")
        table.add_column("Email", style="blue")
        table.add_column("MX", justify="center")
        table.add_column("Détail")

        ok_count = 0
        for r in rows:
            email = r["email_contact"] or ""
            ok, msg = verifier_mx(email)
            if ok:
                ok_count += 1
            table.add_row(
                str(r["id"]),
                (r["nom"] or "")[:30],
                email,
                "[green]OK[/green]" if ok else "[red]KO[/red]",
                msg,
            )
        console.print(table)
        console.print(
            f"\n[bold]{ok_count}/{len(rows)}[/bold] domaines avec MX valide."
        )
    finally:
        conn.close()


def main() -> None:
    """Point d'entrée pour ``python -m prospection.mail.mx_check``."""
    app()


if __name__ == "__main__":
    main()
