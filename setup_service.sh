#!/bin/bash
# Install Polymarket Dashboard as a systemd service
# Run: sudo bash setup_service.sh

set -e

SERVICE_FILE="/etc/systemd/system/polymarket-dashboard.service"

cat > "$SERVICE_FILE" << 'SERVICEEOF'
[Unit]
Description=Polymarket News-Scalp Bot Dashboard
After=network.target network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
Group=root
WorkingDirectory=/root/polymarket-bot
ExecStart=/usr/bin/python3 /root/polymarket-bot/dashboard.py --host 0.0.0.0 --port 8765
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal
SyslogIdentifier=polymarket-dashboard

NoNewPrivileges=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
SERVICEEOF

echo "✓ Service file written to $SERVICE_FILE"

systemctl daemon-reload
echo "✓ systemd reloaded"

systemctl enable polymarket-dashboard
echo "✓ Service enabled"

# Kill any running instances first
pkill -f "dashboard.py" 2>/dev/null || true
sleep 1

systemctl start polymarket-dashboard
echo "✓ Service started"

sleep 2
systemctl status polymarket-dashboard --no-pager -l

echo ""
echo "========================================="
echo "  Dashboard: http://100.100.37.83:8765"
echo "========================================="
