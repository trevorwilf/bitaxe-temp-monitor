# How to Deploy with Docker Compose

This guide explains how to run the Bitaxe application on a Linux server using Docker Compose. This is the recommended method for a stable, long-running deployment, as it handles container creation, networking, and restarting automatically.

-----

## Prerequisites 📋

Before you begin, ensure you have the following set up on your Linux server:

  * You are connected to your server via an SSH session.
  * **Docker** is installed.
  * **Docker Compose** is installed.

-----

## Step 1: Get the Project Files

First, you need to get the application code and configuration files onto your server. The easiest way is to clone the project repository using Git.

1.  **Clone the repository** (replace the URL with the actual project's Git URL):

    ```bash
    git clone https://github.com/andewkuehne/bitaxe-temp-monitor.git
    ```

2.  **Navigate into the new project directory:**

    ```bash
    cd bitaxe-temp-monitor
    ```

    This directory should contain your `Dockerfile`, `docker-compose.yaml`, `main.py`, and other necessary files.

-----

## Step 2: Create or Update Your Configuration

The application uses a runtime `config.json` file for settings. Runtime state is
stored in `data/` so configuration, logs, recovery state, and tuning evidence remain
available when the container is replaced. If a configuration is not already
present, copy the safe example before launching:

```bash
mkdir -p data/logs
test -f data/config.json || cp config.example.json data/config.json
```

You can then edit `config.json`, or configure miners through the web interface.
The Compose configuration mounts the entire `data/` directory at `/data` in the
container.

-----

## Step 3: Launch the Application 🚀

With the files in place, you can now launch the application using a single Docker Compose command.

1.  **Run the application in detached mode.** The `-d` flag tells it to run in the background, so it will keep running even after you close your SSH session.

    ```bash
    docker compose up -d
    ```

2.  Docker Compose will now automatically:

      * **Build** the Docker image from the `Dockerfile` (if it hasn't been built before).
      * **Create** a container with the settings from your `docker-compose.yaml` file.
      * **Start** the application.

-----

## Step 4: Access the Web Interface

The application is now running and accessible on your network.

> **Security note:** The web interface has no built-in authentication and can
> change miner hardware settings. Do not expose port 5050 to the public
> internet; restrict it to a trusted LAN, firewall, VPN, or authenticated proxy.

1.  **Find your server's IP address** by running this command in the server's terminal:

    ```bash
    hostname -I
    ```

2.  **Open a web browser** on your computer and navigate to the server's IP address on port `5050`:

    ```
    http://<your_server_ip_address>:5050
    ```

-----

## Managing the Application ⚙️

Here are some common commands for managing your running application:

  * **View Logs:** To see the live output from the application (useful for debugging), use:

    ```bash
    docker compose logs -f
    ```

    (Press `Ctrl+C` to stop viewing the logs).

  * **Stop the Application:** To stop and remove the running container, use:

    ```bash
    docker compose down
    ```

  * **Restart the Application:**

    ```bash
    docker compose restart
    ```

  * **Update the Application:** After pulling new changes with `git pull`, you can rebuild and restart the app with:

    ```bash
    docker compose up -d --build
    ```
