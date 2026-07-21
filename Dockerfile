# Use an official Python runtime as a parent image
FROM python:3.10-alpine

# Set the working directory in the container
WORKDIR /app

# Copy the requirements file into the container
COPY requirements.txt .

# Install any needed packages specified in requirements.txt
RUN pip install --no-cache-dir -r requirements.txt \
    && pip uninstall --yes wheel setuptools pip

# Copy only the files required by the headless application.
COPY autotune.py config.py recovery.py headless.py cpu_voltage_scaling_safeguards.csv ./
COPY templates ./templates

# Make port 5000 available to the world outside this container
EXPOSE 5000

# Define the command to run the app using Gunicorn.
# The Flask app lives in headless.py (main.py imports it as web_app).
CMD ["gunicorn", "--workers", "1", "--threads", "8", "--bind", "0.0.0.0:5000", "headless:create_app()"]
