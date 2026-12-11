#!/bin/sh
# Removes JustCreate: browser registrations, the login item, the app. Your library (~/JustCreate) stays.
#   sh /Applications/JustCreate.app/Contents/Resources/uninstall.sh
APP=/Applications/JustCreate.app
"$APP/Contents/MacOS/JustCreate" unregister
launchctl bootout "gui/$(id -u)/com.justcreate.app" 2>/dev/null || true
echo "Removing $APP (asks for your password)"
sudo rm -rf "$APP"
sudo pkgutil --forget com.justcreate.app >/dev/null 2>&1 || true
echo "JustCreate removed. Your library is still in ~/JustCreate."
