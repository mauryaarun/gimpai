#!/usr/bin/env bash

# Exit immediately if a command exits with a non-zero status
set -e

PLUGIN_NAME="gimpai"
SCRIPT_FILE="gimpai.py"

echo "Checking system for GIMP 3.0 directories..."

# 1. Detect OS and set target GIMP 3.2 plugin path
if [[ "$OSTYPE" == "linux-gnu"* ]]; then
    TARGET_DIR="$HOME/.config/GIMP/3.2/plug-ins/$PLUGIN_NAME"
elif [[ "$OSTYPE" == "darwin"* ]]; then
    TARGET_DIR="$HOME/Library/Application Support/GIMP/3.0/plug-ins/$PLUGIN_NAME"
else
    echo "❌ Error: Unsupported OS type: $OSTYPE"
    exit 1
fi

# 2. Check if the source gimpai.py file exists in the current directory
if [ ! -f "$SCRIPT_FILE" ]; then
    echo "❌ Error: '$SCRIPT_FILE' not found in the current directory."
    echo "Please run this install script from the same folder where your '$SCRIPT_FILE' is located."
    exit 1
fi

# 3. Create the plugin directory structure if it doesn't exist
echo "Creating directory: $TARGET_DIR"
mkdir -p "$TARGET_DIR"

# 4. Copy the script to the target folder
echo "Installing $SCRIPT_FILE to $TARGET_DIR..."
cp "$SCRIPT_FILE" "$TARGET_DIR/"

# 5. Make the script executable (Crucial for GIMP to discover it)
echo "Setting executable permissions..."
chmod +x "$TARGET_DIR/$SCRIPT_FILE"

echo "--------------------------------------------------------"
echo "🎉 Success! $PLUGIN_NAME has been installed successfully."
echo "🔄 Please restart GIMP to load your new plugin."
echo "📍 Location: $TARGET_DIR/$SCRIPT_FILE"
echo "--------------------------------------------------------"
