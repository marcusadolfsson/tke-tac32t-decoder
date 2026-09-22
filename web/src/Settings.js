import React, { useState, useEffect } from 'react';
import './Analytics.css';

const Settings = () => {
  const [settings, setSettings] = useState(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState(null);
  const [error, setError] = useState(null);

  // Use same origin - nginx proxies /api/* to port 4003 internally
  const settingsUrl = `${window.location.origin}`;

  useEffect(() => {
    loadSettings();
  }, []);

  const loadSettings = async () => {
    try {
      setLoading(true);
      const response = await fetch(`${settingsUrl}/api/settings`);
      if (!response.ok) throw new Error('Failed to load settings');
      const data = await response.json();
      setSettings(data);
      setError(null);
    } catch (err) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  };

  const handleSave = async () => {
    try {
      setSaving(true);
      setMessage(null);
      setError(null);

      const response = await fetch(`${settingsUrl}/api/settings`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json'
        },
        body: JSON.stringify(settings)
      });

      if (!response.ok) throw new Error('Failed to save settings');

      const result = await response.json();
      setMessage(result.message || 'Settings saved successfully! Restart services to apply changes.');
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  };

  const handleReset = async () => {
    if (!window.confirm('Reset all settings to defaults? This cannot be undone.')) {
      return;
    }

    try {
      setSaving(true);
      setMessage(null);
      setError(null);

      const response = await fetch(`${settingsUrl}/api/settings/reset`, {
        method: 'POST'
      });

      if (!response.ok) throw new Error('Failed to reset settings');

      await loadSettings();
      setMessage('Settings reset to defaults!');
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  };

  const updateField = (section, field, value) => {
    setSettings({
      ...settings,
      [section]: {
        ...settings[section],
        [field]: value
      }
    });
  };

  if (loading) {
    return (
      <div className="analytics-container">
        <h1>Settings</h1>
        <div className="loading">Loading settings...</div>
      </div>
    );
  }

  if (error && !settings) {
    return (
      <div className="analytics-container">
        <h1>Settings</h1>
        <div className="error-message">Error: {error}</div>
        <button onClick={loadSettings} className="btn-primary">Retry</button>
      </div>
    );
  }

  return (
    <div className="analytics-container">
      <div className="settings-header">
        <h1>System Settings</h1>
        <div className="settings-actions">
          <button
            onClick={handleSave}
            disabled={saving}
            className="btn-primary"
          >
            {saving ? 'Saving...' : 'Save Settings'}
          </button>
          <button
            onClick={handleReset}
            disabled={saving}
            className="btn-secondary"
          >
            Reset to Defaults
          </button>
        </div>
      </div>

      {message && (
        <div className="success-message">
          {message}
        </div>
      )}

      {error && (
        <div className="error-message">
          Error: {error}
        </div>
      )}

      <div className="settings-section">
        <h2>MQTT Broker</h2>
        <p className="section-description">Configure connection to your MQTT broker</p>

        <div className="form-group">
          <label>Broker Address:</label>
          <input
            type="text"
            value={settings.mqtt.broker}
            onChange={(e) => updateField('mqtt', 'broker', e.target.value)}
            placeholder="localhost or 192.168.1.100"
          />
          <span className="field-help">Hostname or IP address of MQTT broker</span>
        </div>

        <div className="form-group">
          <label>Port:</label>
          <input
            type="number"
            value={settings.mqtt.port}
            onChange={(e) => updateField('mqtt', 'port', parseInt(e.target.value))}
            placeholder="1883"
          />
        </div>

        <div className="form-group">
          <label>WebSocket Port:</label>
          <input
            type="number"
            value={settings.mqtt.websocket_port}
            onChange={(e) => updateField('mqtt', 'websocket_port', parseInt(e.target.value))}
            placeholder="9001"
          />
          <span className="field-help">WebSocket port (use 443 if behind reverse proxy like Caddy, or 9001 for direct Mosquitto)</span>
        </div>

        <div className="form-group">
          <label>Username:</label>
          <input
            type="text"
            value={settings.mqtt.username}
            onChange={(e) => updateField('mqtt', 'username', e.target.value)}
            placeholder="(optional)"
          />
        </div>

        <div className="form-group">
          <label>Password:</label>
          <input
            type="password"
            value={settings.mqtt.password === '***REDACTED***' ? '' : settings.mqtt.password}
            onChange={(e) => updateField('mqtt', 'password', e.target.value)}
            placeholder={settings.mqtt.password === '***REDACTED***' ? '(leave blank to keep current)' : '(optional)'}
          />
        </div>
      </div>

      <div className="settings-section">
        <h2>Network Interface</h2>
        <p className="section-description">Configure network interface for packet sniffing</p>

        <div className="form-group">
          <label>Interface Name:</label>
          <input
            type="text"
            value={settings.network.interface}
            onChange={(e) => updateField('network', 'interface', e.target.value)}
            placeholder="eth0"
          />
          <span className="field-help">Network interface to capture elevator packets (e.g., eth0, ens256)</span>
        </div>
      </div>

      <div className="settings-section">
        <h2>InfluxDB Database</h2>
        <p className="section-description">Configure InfluxDB for time-series data storage</p>

        <div className="form-group">
          <label>URL:</label>
          <input
            type="text"
            value={settings.influxdb.url}
            onChange={(e) => updateField('influxdb', 'url', e.target.value)}
            placeholder="elevators-influxdb.example.com"
          />
          <span className="field-help">InfluxDB URL (https:// will be added automatically if not specified)</span>
        </div>

        <div className="form-group">
          <label>Organization:</label>
          <input
            type="text"
            value={settings.influxdb.org}
            onChange={(e) => updateField('influxdb', 'org', e.target.value)}
            placeholder="elevator"
          />
        </div>

        <div className="form-group">
          <label>Bucket:</label>
          <input
            type="text"
            value={settings.influxdb.bucket}
            onChange={(e) => updateField('influxdb', 'bucket', e.target.value)}
            placeholder="elevator_data"
          />
        </div>

        <div className="form-group">
          <label>Username:</label>
          <input
            type="text"
            value={settings.influxdb.username}
            onChange={(e) => updateField('influxdb', 'username', e.target.value)}
            placeholder="admin"
          />
        </div>

        <div className="form-group">
          <label>Password:</label>
          <input
            type="password"
            value={settings.influxdb.password === '***REDACTED***' ? '' : settings.influxdb.password}
            onChange={(e) => updateField('influxdb', 'password', e.target.value)}
            placeholder={settings.influxdb.password === '***REDACTED***' ? '(leave blank to keep current)' : 'password'}
          />
        </div>

        <div className="form-group">
          <label>Auth Token:</label>
          <input
            type="password"
            value={settings.influxdb.token === '***REDACTED***' ? '' : settings.influxdb.token}
            onChange={(e) => updateField('influxdb', 'token', e.target.value)}
            placeholder={settings.influxdb.token === '***REDACTED***' ? '(leave blank to keep current)' : 'token'}
          />
        </div>
      </div>

      <div className="settings-footer">
        <button
          onClick={handleSave}
          disabled={saving}
          className="btn-primary btn-large"
        >
          {saving ? 'Saving...' : 'Save All Settings'}
        </button>
        <p className="footer-note">
          Note: Services will be automatically restarted after saving to apply changes.
        </p>
      </div>
    </div>
  );
};

export default Settings;
