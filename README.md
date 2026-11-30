# Lliga Fantasy

App de les nostres lligues de LaLiga Fantasy (Zakrificados i Rabos Marítimos).

- **App:** https://maartii16.github.io/liga-fantasy/ (cal el PIN del grup)
- Les dades s'actualitzen soles cada dia a les 7:17 i quan algú prem «Refrescar datos» a l'app.
- Totes les dades van xifrades: sense el PIN no es veu res.

## Com funciona
`.github/workflows/sync.yml` executa `ci_run.py`, que descarrega les dades amb `fantasy_sync.py`,
les xifra amb el PIN i publica l'app a GitHub Pages. L'estat (sessió, històrics, excepcions,
jornades de Copa) es guarda xifrat a `state.enc`.

## Secrets del repositori (Settings → Secrets and variables → Actions)
| Secret | Què és |
|---|---|
| `LALIGA_TOKENS` | Contingut de `tokens.json` (sessió de LaLiga). Si caduca: `python fantasy_sync.py login` a l'ordinador i enganxa el nou contingut. |
| `APP_PIN` | PIN del grup |
| `STATE_KEY` | Clau aleatòria per xifrar l'estat |
| `DISPATCH_TOKEN` | Token de GitHub (només permís *Actions: write* en aquest repositori) perquè el botó de refrescar funcioni |

Projecte no oficial; LaLiga pot canviar la seva API sense avisar.
