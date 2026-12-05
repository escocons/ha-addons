# Es Cocons Add-ons für Home Assistant

## EC Deploy

Holt in einem festen Abstand den Zweig `main` eines Git-Repositorys (per SSH-Deploy-Key, nur lesen)
und spielt geänderte Helfer, Skripte, Automationen und Dashboards über die Werkzeuge im Repository
in Home Assistant ein. Pakete und eine eigene Integration werden nur kopiert; ein nötiger Neustart
wird gemeldet, nie selbst ausgelöst. Der öffentliche Teil des Deploy-Keys steht im Attribut
`deploy_key` des Sensors `sensor.ec_deploy`.

Dieses Repository enthält nur den Programmcode des Add-ons, keine Zugangsdaten.
