Part of the setup and usage guides. Index: [README](../../README.md).

### iOS Shortcut / Siri (optional)

1. `make wake-shortcut`: creates a token in SSM, copies it to your clipboard, and prints the URL.
   AirDrop or paste the token to your phone.
2. Shortcuts app → **+** → add **Get Contents of URL**:
   - URL: `<printed URL>/shortcut?action=wake`, Method **GET**
   - Headers: `X-Wake-Token` = the token
3. Add **Show Result** (or **Speak Text**) after it, and name the Shortcut **Wake agent**.
   "Hey Siri, wake agent" now works. Duplicate it with `action=status` / `action=sleep` if you want.

Rotate the token with `make wake-shortcut FLAGS=--rotate` and update the header in the Shortcut.

`make wake-logs` shows the bot's recent requests if something doesn't respond.
