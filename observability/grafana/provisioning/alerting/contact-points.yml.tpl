# Contact points TEMPLATE. Rendered into secrets/contact-points.yml at `make
# up-observability` time; the rendered file is gitignored and is what Grafana
# actually mounts.
apiVersion: 1

contactPoints:
  - orgId: 1
    name: telegram-alerts
    receivers:
      - uid: tg-alerts
        type: telegram
        settings:
          bottoken: __TG_ALERTS_BOT_TOKEN__
          # Rendered, not interpolated: Grafana expands $VARs after parsing the
          # YAML, so a negative group chat_id arrives as a NUMBER and the
          # telegram config rejects it - no quoting in this file can prevent
          # that. `make up-observability` renders this template into
          # secrets/contact-points.yml (gitignored, quoted correctly) and
          # mounts that.
          chatid: "__TG_ALERTS_CHAT_ID__"
          message: |
            {{ range .Alerts }}{{ if eq .Status "firing" }}🔴{{ else }}✅{{ end }} {{ .Labels.alertname }}
            {{ .Annotations.summary }}
            {{ end }}
