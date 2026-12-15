# Configuring a Developer Environment

## Standard Configuration

### Docker, docker-machine, and Vagrant

#### Linux

#### OSX

### hscl

### PyCharm

### Running the tests

## Advanced Topics

### Download verification

Set `RECAPTCHA_ENTERPRISE_MIN_SCORE` in `hydroshare/local_settings.py` to
configure the minimum accepted reCAPTCHA risk score. It must be a number from
0 to 1, inclusive, and defaults to `0.5`. Scores equal to the threshold pass;
lower scores are rejected.
