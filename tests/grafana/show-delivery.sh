#!/bin/sh
# Test stand-in for the Grafana image's /run.sh, mounted over it by
# tests/grafana/run.sh. The service's command ends in `exec /run.sh`, so this
# runs in Grafana's place and shows what the command decided and wrote about
# where alerts are sent, without starting Grafana or sending anything.
echo "KIND=$GRAFANA_ALERT_KIND"
cat /etc/grafana/provisioning/alerting/delivery.yml
