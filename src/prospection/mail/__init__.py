"""Module 5 — Délivrabilité MX, revue humaine et envoi SMTP sécurisé.

Sous-modules :
  * ``mx_check``  : vérification DNS MX (dnspython) avant envoi.
  * ``review``    : interface CLI interactive (typer + rich) de revue humaine
                    des prospects QUALIFIE (valider / éditer / refuser / sauter).
  * ``sender``    : envoi SMTP sécurisé avec quota journalier, pause aléatoire
                    et mode ``--dry-run`` par défaut.

Machine à états concernée (Module 5) :
  QUALIFIE  -> {A_ENVOYER, REFUSE}      (revue humaine, review.py)
  A_ENVOYER -> {ENVOYE, ERREUR_MX, BOUNCE}  (envoi SMTP, sender.py)
"""
