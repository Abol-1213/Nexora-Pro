# Bundled game artwork and Nexora branding

The Windows release bundles local JPEG artwork for Counter-Strike 2, VALORANT, and Call of Duty. The release workflow fetches the game-library artwork from Steam's public asset CDN and VALORANT wallpaper artwork from Riot's official media archive, then packages the images in the executable. The app does not fetch game art at runtime.

The Nexora logo is generated once by `scripts/create_icon.py`. The same generated PNG is used inside the app, while the ICO is built from that exact PNG for the executable resource, installer, Start Menu and desktop shortcuts.

Game names, logos and artwork remain the property of their respective publishers. They are included only to identify the games in the app.
