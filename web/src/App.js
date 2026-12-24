import React, { useState, useEffect, useMemo } from 'react';
import { Routes, Route, Link, useNavigate, useLocation } from 'react-router-dom';
import mqtt from 'mqtt';
import './App.css';
import Analytics from './Analytics';
import Settings from './Settings';

// ============ PURE UTILITY FUNCTIONS (defined outside component) ============

const getMotionBadgeClass = (motion, isParking, door) => {
  if (motion === 'offline') return 'error';
  if (isParking) return 'warning';
  if (motion === 'moving' || motion === 'slowing') return 'moving';
  if (motion === 'aligning' || door === 'open') return 'info';
  return 'online';  // stopped, leveling, brake_release
};

const getStatusText = (motion, isParking, door) => {
  if (motion === 'offline') return 'Offline';
  if (isParking) return 'Parking';
  if (motion === 'moving' || motion === 'slowing') return 'Moving';
  if (motion === 'aligning') return 'Aligning';
  if (door === 'open') return 'Door Open';
  return 'Stopped';  // stopped, leveling, brake_release, pre_depart
};

const formatMotion = (motion) => {
  return motion.split('_').map(word =>
    word.charAt(0).toUpperCase() + word.slice(1)
  ).join(' ');
};

const getMotionDetail = (motion) => {
  if (motion === 'aligning') return 'Stopped';
  return formatMotion(motion);
};

const getDirectionIcon = (direction) => {
  if (direction === 'up') return '↑';
  if (direction === 'down') return '↓';
  return '—';
};

const getDoorStatusIcon = (door) => {
  if (door === 'open') return 'door_open';
  if (door === 'closed') return 'door_front';
  if (door === 'opening') return 'door_sliding';
  if (door === 'closing') return 'door_sliding';
  return 'question_mark';
};

const getMotionIcon = (motion) => {
  if (motion === 'moving') return '▶';
  if (motion === 'slowing') return '▷';
  if (motion === 'leveling') return '◈';
  if (motion === 'brake_release') return '◉';
  return '■';  // stopped
};

// ============ MAIN COMPONENT ============

function App() {
  const navigate = useNavigate();
  const location = useLocation();
  const [elevators, setElevators] = useState({
    1: { floor: null, motion: 'unknown', direction: null, door: 'unknown', travel_direction: null, service_direction: null, is_independent_service: false, is_safe_mode: false, is_maintenance: false, is_watchdog: false, is_fire_recall: false, is_firefighter: false, lastUpdate: null },
    2: { floor: null, motion: 'unknown', direction: null, door: 'unknown', travel_direction: null, service_direction: null, is_independent_service: false, is_safe_mode: false, is_maintenance: false, is_watchdog: false, is_fire_recall: false, is_firefighter: false, lastUpdate: null },
    3: { floor: null, motion: 'unknown', direction: null, door: 'unknown', travel_direction: null, service_direction: null, is_independent_service: false, is_safe_mode: false, is_maintenance: false, is_watchdog: false, is_fire_recall: false, is_firefighter: false, lastUpdate: null },
    4: { floor: null, motion: 'unknown', direction: null, door: 'unknown', travel_direction: null, service_direction: null, is_independent_service: false, is_safe_mode: false, is_maintenance: false, is_watchdog: false, is_fire_recall: false, is_firefighter: false, lastUpdate: null }
  });
  const [hallCalls, setHallCalls] = useState({
    1: { up: [], down: [] },  // Bank 1 (Cars 1-3)
    2: { up: [], down: [] }   // Bank 2 (Car 4)
  });
  const [floorSelections, setFloorSelections] = useState({
    1: [],  // Car 1 selected floors
    2: [],  // Car 2 selected floors
    3: [],  // Car 3 selected floors
    4: []   // Car 4 selected floors
  });
  const [isConnected, setIsConnected] = useState(false);
  const [lastMqttUpdate, setLastMqttUpdate] = useState('Never');
  const [config, setConfig] = useState(null);

  // Server-provided pending hall calls (from decoder's pending state)
  // Format: { 1: { up: [floor, ...], down: [floor, ...] }, 2: { ... } }
  const [pendingHallsFromServer, setPendingHallsFromServer] = useState({
    1: { up: [], down: [] },
    2: { up: [], down: [] }
  });

  // Selections recently cleared (for fade-out animation, same pattern as hall calls pending)
  // Format: { carId: { floor: clearedAt, ... } }
  const [clearingSelections, setClearingSelections] = useState({});

  // Predictions from predictor service
  // Format: { "floor-direction": { floor, direction, predicted_car, eta_seconds, confidence, timestamp, receivedAt } }
  const [predictions, setPredictions] = useState({});
  const [pendingPredictions, setPendingPredictions] = useState({});  // Cleared predictions still showing

  // Per-car alerts from predictor service
  // Format: { carId: { type: "door_held"|"new_stop", floor: X, message: "...", timestamp: ... } }
  const [carAlerts, setCarAlerts] = useState({});

  // Virtual countdowns from predictor service (floors 1-7 ambient predictions)
  // Format: { 1: [{ floor, direction, seconds, car, confidence, alert }, ...], 2: [...] }
  const [virtualCountdowns, setVirtualCountdowns] = useState({
    1: [],  // Bank 1 virtual countdowns
    2: []   // Bank 2 virtual countdowns
  });

  // Feed quality from sniffer (degraded = UDP feed dropping packets)
  const [feedQuality, setFeedQuality] = useState(null);

  // Load configuration from settings API at runtime
  useEffect(() => {
    const loadConfig = async () => {
      try {
        // Use same origin - nginx proxies /api/* to port 4003 internally
        const response = await fetch(`${window.location.origin}/api/settings`);
        if (response.ok) {
          const data = await response.json();
          setConfig(data);
          console.log('Loaded configuration from settings API');
        } else {
          console.warn('Failed to load config, using defaults');
          setConfig({
            mqtt: { broker: 'localhost', websocket_port: 9001 },
            domains: { enabled: false }
          });
        }
      } catch (err) {
        console.error('Error loading config:', err);
        setConfig({
          mqtt: { broker: 'localhost', websocket_port: 9001 },
          domains: { enabled: false }
        });
      }
    };
    loadConfig();
  }, []);

  useEffect(() => {
    if (!config) return; // Wait for config to load

    // Build MQTT WebSocket URL from MQTT broker settings
    // Auto-detect protocol: use WSS if current page is HTTPS, otherwise WS
    const protocol = window.location.protocol === 'https:' ? 'wss' : 'ws';
    const mqttUrl = `${protocol}://${config.mqtt.broker}:${config.mqtt.websocket_port}`;

    console.log('Connecting to MQTT broker:', mqttUrl);

    // Build connection options with authentication if provided
    const mqttOptions = {
      reconnectPeriod: 5000,
      connectTimeout: 30000,
      keepalive: 60  // Send ping every 60 seconds to keep connection alive
    };

    // Add credentials if they exist in config
    if (config.mqtt.username) {
      mqttOptions.username = config.mqtt.username;
    }
    if (config.mqtt.password) {
      mqttOptions.password = config.mqtt.password;
    }

    // Connect to MQTT broker
    const client = mqtt.connect(mqttUrl, mqttOptions);

    client.on('connect', () => {
      console.log('Connected to MQTT broker');
      setIsConnected(true);

      // Check if client is still connected before subscribing
      if (!client.connected) {
        console.warn('Client disconnected before subscribing');
        return;
      }

      // Subscribe to elevator status, hall calls, floor selection, prediction, and alert topics
      // All topics are retained, so we get current state on connect
      client.subscribe([
        'elevator/+/status',
        'elevator/+/selections',
        'elevator/+/alert',
        'elevator/bank1/halls/up',
        'elevator/bank1/halls/down',
        'elevator/bank2/halls/up',
        'elevator/bank2/halls/down',
        'elevator/bank1/halls/pending',
        'elevator/bank2/halls/pending',
        'elevator/bank1/predictions',
        'elevator/bank2/predictions',
        'elevator/bank1/virtual_countdown',
        'elevator/bank2/virtual_countdown',
        'elevator/feed_quality'
      ], (err) => {
        if (err) {
          console.error('Subscription error:', err);
        } else {
          console.log('Subscribed to elevator topics');
        }
      });
    });

    client.on('message', (topic, message) => {
      try {
        // Receiving a message proves we're connected
        setIsConnected(true);

        // Handle empty messages (used to clear retained messages)
        const msgStr = message.toString();
        if (msgStr === '' || msgStr.length === 0) {
          // Empty message - check if it's an alert topic to clear
          const alertMatch = topic.match(/elevator\/car(\d+)\/alert/);
          if (alertMatch) {
            const carId = parseInt(alertMatch[1]);
            setCarAlerts(prev => {
              const { [carId]: _, ...rest } = prev;
              return rest;
            });
          }
          return;
        }

        const data = JSON.parse(msgStr);

        // Handle elevator status messages
        const carMatch = topic.match(/elevator\/car(\d+)\/status/);
        if (carMatch) {
          const carId = parseInt(carMatch[1]);

          setElevators(prev => ({
            ...prev,
            [carId]: {
              ...data,
              lastUpdate: new Date()
            }
          }));

          setLastMqttUpdate(new Date().toLocaleTimeString());
        }

        // Handle hall call state messages (retained)
        // Topics: elevator/bank{1,2}/halls/{up,down}
        // New format: {"floors": [...], "timestamp": ...} or old format: [...]
        // Note: Server now holds hall calls as "active" until door opens at floor,
        // so we just update state directly. Pending state comes from halls/pending topic.
        const hallMatch = topic.match(/elevator\/bank(\d+)\/halls\/(up|down)/);
        if (hallMatch) {
          const bank = parseInt(hallMatch[1]);
          const direction = hallMatch[2];
          // Handle new format {"floors": [...], "timestamp": ...} or old format [...]
          const newFloors = Array.isArray(data) ? data : (data?.floors || []);

          setHallCalls(prev => ({
            ...prev,
            [bank]: {
              ...prev[bank],
              [direction]: newFloors
            }
          }));
          setLastMqttUpdate(new Date().toLocaleTimeString());
        }

        // Handle pending hall calls from server (for flash effect)
        // Topics: elevator/bank{1,2}/halls/pending → [{ floor, direction }, ...]
        const pendingMatch = topic.match(/elevator\/bank(\d+)\/halls\/pending/);
        if (pendingMatch) {
          const bank = parseInt(pendingMatch[1]);
          const pendingList = Array.isArray(data) ? data : [];

          // Group by direction
          const upFloors = pendingList.filter(p => p.direction === 'up').map(p => p.floor);
          const downFloors = pendingList.filter(p => p.direction === 'down').map(p => p.floor);

          setPendingHallsFromServer(prev => ({
            ...prev,
            [bank]: { up: upFloors, down: downFloors }
          }));
        }

        // Handle floor selection state messages (retained)
        // Topics: elevator/car{1-4}/selections → [floor, floor, ...]
        // Cleared floors are tracked client-side for fade-out animation
        const selectMatch = topic.match(/elevator\/car(\d+)\/selections$/);
        if (selectMatch) {
          const carId = parseInt(selectMatch[1]);
          const newFloors = Array.isArray(data) ? data : [];

          // Detect cleared floors for fade-out animation
          setFloorSelections(prev => {
            const prevFloors = prev[carId] || [];
            const cleared = prevFloors.filter(f => !newFloors.includes(f));
            if (cleared.length > 0) {
              const now = Date.now();
              setClearingSelections(cs => ({
                ...cs,
                [carId]: {
                  ...(cs[carId] || {}),
                  ...Object.fromEntries(cleared.map(f => [f, now]))
                }
              }));
            }
            return { ...prev, [carId]: newFloors };
          });
          setLastMqttUpdate(new Date().toLocaleTimeString());
        }

        // Handle per-car alerts from predictor service
        // Topics: elevator/car{1-4}/alert → { type, floor, message, timestamp } or null/empty
        const alertMatch = topic.match(/elevator\/car(\d+)\/alert/);
        if (alertMatch) {
          const carId = parseInt(alertMatch[1]);
          if (data === null || data === '' || !data) {
            // Alert cleared (null, empty string, or falsy)
            setCarAlerts(prev => {
              const { [carId]: _, ...rest } = prev;
              return rest;
            });
          } else {
            // New alert
            setCarAlerts(prev => ({
              ...prev,
              [carId]: data
            }));
          }
        }

        // Handle predictions from predictor service (both banks)
        const predMatch = topic.match(/elevator\/bank(\d+)\/predictions/);
        if (predMatch) {
          const bank = parseInt(predMatch[1]);
          const newPredictions = Array.isArray(data) ? data : [];
          const now = Date.now();

          setPredictions(prev => {
            const updated = { ...prev };
            // Get keys for this bank only
            const bankPrefix = `bank${bank}-`;
            const prevBankKeys = new Set(
              Object.keys(prev).filter(k => k.startsWith(bankPrefix))
            );

            // Add/update predictions for this bank
            for (const pred of newPredictions) {
              const key = `bank${bank}-${pred.floor}-${pred.direction}`;
              const existing = prev[key];
              // Reset receivedAt if ETA changed significantly (new calculation from backend)
              const etaChanged = existing && Math.abs(existing.eta_seconds - pred.eta_seconds) >= 2;
              updated[key] = {
                ...pred,
                bank,
                receivedAt: etaChanged ? now : (existing?.receivedAt || now)
              };
              prevBankKeys.delete(key);
            }

            // Move cleared predictions to pending
            if (prevBankKeys.size > 0) {
              setPendingPredictions(pending => {
                const newPending = { ...pending };
                for (const key of prevBankKeys) {
                  if (prev[key]) {
                    newPending[key] = { ...prev[key], clearedAt: now };
                  }
                }
                return newPending;
              });
            }

            // Remove cleared keys from this bank
            for (const key of prevBankKeys) {
              delete updated[key];
            }

            return updated;
          });
          setLastMqttUpdate(new Date().toLocaleTimeString());
        }

        // Handle virtual countdown timers from predictor service (floors 1-7 ambient predictions)
        const virtualCountdownMatch = topic.match(/elevator\/bank(\d+)\/virtual_countdown/);
        if (virtualCountdownMatch) {
          const bank = parseInt(virtualCountdownMatch[1]);
          const countdownData = Array.isArray(data) ? data : [];
          setVirtualCountdowns(prev => ({ ...prev, [bank]: countdownData }));
        }

        // Handle feed quality from sniffer
        if (topic === 'elevator/feed_quality') {
          setFeedQuality(data);
        }
      } catch (error) {
        console.error('Error parsing MQTT message:', error);
      }
    });

    client.on('error', (error) => {
      console.error('MQTT error:', error);
      setIsConnected(false);
    });

    client.on('close', () => {
      console.log('MQTT connection closed');
      setIsConnected(false);
    });

    client.on('reconnect', () => {
      console.log('Reconnecting to MQTT broker...');
    });

    return () => {
      client.end();
    };
  }, [config]);

  // Timer to clear pending predictions and clearing selections
  useEffect(() => {
    const interval = setInterval(() => {
      const now = Date.now();
      const PENDING_TIMEOUT = 5000;

      // Clear old pending predictions
      setPendingPredictions(prev => {
        const updated = {};
        let changed = false;
        for (const [key, pred] of Object.entries(prev)) {
          if (now - pred.clearedAt < PENDING_TIMEOUT) {
            updated[key] = pred;
          } else {
            changed = true;
          }
        }
        return changed ? updated : prev;
      });

      // Clear old clearing selections (same timeout)
      setClearingSelections(prev => {
        const updated = {};
        let changed = false;
        for (const [carId, floors] of Object.entries(prev)) {
          const kept = {};
          for (const [floor, clearedAt] of Object.entries(floors)) {
            if (now - clearedAt < PENDING_TIMEOUT) {
              kept[floor] = clearedAt;
            } else {
              changed = true;
            }
          }
          if (Object.keys(kept).length > 0) {
            updated[carId] = kept;
          } else if (Object.keys(floors).length > 0) {
            changed = true;
          }
        }
        return changed ? updated : prev;
      });
    }, 500);

    return () => clearInterval(interval);
  }, []);

  // Force re-render every second for countdown (memoize tick to use in deps)
  const [tick, setTick] = useState(0);
  useEffect(() => {
    const timer = setInterval(() => setTick(t => t + 1), 1000);
    return () => clearInterval(timer);
  }, []);

  // Memoized predictions by car (computed once per tick, not per render)
  const predictionsByCar = useMemo(() => {
    const now = Date.now();
    const result = { 1: [], 2: [], 3: [], 4: [] };

    // Active predictions
    for (const [key, pred] of Object.entries(predictions)) {
      const carId = pred.predicted_car;
      const bank = carId <= 3 ? 1 : 2;
      const elapsed = (now - pred.receivedAt) / 1000;
      const remainingEta = Math.max(0, pred.eta_seconds - elapsed);
      const hallCallPending = pendingHallsFromServer[bank]?.[pred.direction]?.includes(pred.floor);
      result[carId].push({
        ...pred,
        key,
        remainingEta,
        isPending: hallCallPending
      });
    }

    // Pending (cleared) predictions
    for (const [key, pred] of Object.entries(pendingPredictions)) {
      const carId = pred.predicted_car;
      const bank = carId <= 3 ? 1 : 2;
      const hallCallActive = hallCalls[bank]?.[pred.direction]?.includes(pred.floor);
      const hallCallPending = pendingHallsFromServer[bank]?.[pred.direction]?.includes(pred.floor);
      const activeKey = `bank${bank}-${pred.floor}-${pred.direction}`;

      if (!predictions[activeKey] && (hallCallActive || hallCallPending)) {
        const elapsed = (now - pred.receivedAt) / 1000;
        const remainingEta = Math.max(0, pred.eta_seconds - elapsed);
        result[carId].push({
          ...pred,
          key,
          remainingEta,
          isPending: true
        });
      }
    }

    return result;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [predictions, pendingPredictions, hallCalls, pendingHallsFromServer, tick]);  // tick forces recalculation for countdown

  // Memoized countdowns by floor from virtual_countdown topic
  const quickAccessByFloor = useMemo(() => {
    const result = { 1: [], 2: [] };

    for (const bank of [1, 2]) {
      const quickAccess = virtualCountdowns[bank] || [];

      // Group by floor
      const byFloor = {};
      for (const item of quickAccess) {
        if (!byFloor[item.floor]) {
          byFloor[item.floor] = { floor: item.floor, up: null, down: null };
        }

        byFloor[item.floor][item.direction] = {
          ...item,
          isActive: item.type === 'hall_call',
          isPending: false
        };
      }

      result[bank] = Object.values(byFloor).sort((a, b) => a.floor - b.floor);
    }

    return result;
  }, [virtualCountdowns]);

  // Memoized check for any quick access countdowns
  const hasQuickAccess = useMemo(() => {
    return quickAccessByFloor[1].length > 0 || quickAccessByFloor[2].length > 0;
  }, [quickAccessByFloor]);

  return (
    <div className="app">
      <header className="app-header">
        <div className="header-left">
          <h1>Elevator Monitor</h1>
          <div className="connection-info">
            <span className={`connection-status ${isConnected ? 'connected' : 'disconnected'}`}>
              {isConnected ? '● Connected' : '○ Disconnected'}
            </span>
            <span className="last-update">
              Last update: {lastMqttUpdate}
            </span>
          </div>
        </div>

        {/* Hall Calls for Both Banks */}
        <div className="header-halls">
          {/* Bank 1 */}
          {(hallCalls[1]?.up?.length > 0 || hallCalls[1]?.down?.length > 0) && (
            <>
              <span className="header-halls-label">Bank 1:</span>
              {hallCalls[1]?.up?.length > 0 && (
                <div className="header-hall-group up">
                  <span className="material-symbols-outlined">arrow_upward</span>
                  {hallCalls[1].up.map(floor => (
                    <span key={`b1-up-${floor}`} className={`header-hall-floor ${pendingHallsFromServer[1]?.up?.includes(floor) ? 'pending' : ''}`}>
                      {floor}
                    </span>
                  ))}
                </div>
              )}
              {hallCalls[1]?.down?.length > 0 && (
                <div className="header-hall-group down">
                  <span className="material-symbols-outlined">arrow_downward</span>
                  {hallCalls[1].down.map(floor => (
                    <span key={`b1-down-${floor}`} className={`header-hall-floor ${pendingHallsFromServer[1]?.down?.includes(floor) ? 'pending' : ''}`}>
                      {floor}
                    </span>
                  ))}
                </div>
              )}
            </>
          )}
          {/* Bank 2 */}
          {(hallCalls[2]?.up?.length > 0 || hallCalls[2]?.down?.length > 0) && (
            <>
              <span className="header-halls-label bank2">Bank 2:</span>
              {hallCalls[2]?.up?.length > 0 && (
                <div className="header-hall-group up">
                  <span className="material-symbols-outlined">arrow_upward</span>
                  {hallCalls[2].up.map(floor => (
                    <span key={`b2-up-${floor}`} className={`header-hall-floor ${pendingHallsFromServer[2]?.up?.includes(floor) ? 'pending' : ''}`}>
                      {floor}
                    </span>
                  ))}
                </div>
              )}
              {hallCalls[2]?.down?.length > 0 && (
                <div className="header-hall-group down">
                  <span className="material-symbols-outlined">arrow_downward</span>
                  {hallCalls[2].down.map(floor => (
                    <span key={`b2-down-${floor}`} className={`header-hall-floor ${pendingHallsFromServer[2]?.down?.includes(floor) ? 'pending' : ''}`}>
                      {floor}
                    </span>
                  ))}
                </div>
              )}
            </>
          )}
        </div>

        <div className="header-center">
          <nav className="page-nav">
            <Link
              to="/"
              className={`nav-btn ${location.pathname === '/' ? 'active' : ''}`}
            >
              Dashboard
            </Link>
            <Link
              to="/analytics"
              className={`nav-btn ${location.pathname.startsWith('/analytics') ? 'active' : ''}`}
            >
              Analytics
            </Link>
          </nav>

          <Link
            to="/settings"
            className={`settings-btn ${location.pathname === '/settings' ? 'active' : ''}`}
            title="Settings"
          >
            <span className="material-symbols-outlined">settings</span>
          </Link>
        </div>
      </header>

      <main className="app-main">
        <Routes>
          <Route path="/settings" element={<Settings />} />
          <Route path="/analytics" element={<Analytics />} />
          <Route path="/analytics/:tab" element={<Analytics />} />
          <Route path="/" element={
          <>
          {feedQuality?.degraded && (
            <div className="feed-quality-alert">
              <span className="material-symbols-outlined feed-alert-icon">cell_tower</span>
              <div className="feed-alert-content">
                <span className="feed-alert-title">Elevator data feed degraded</span>
                <span className="feed-alert-detail">
                  {Object.entries(feedQuality.cars || {})
                    .filter(([, m]) => m.degraded)
                    .map(([car, m]) =>
                      `${car.replace('car', 'Car ')}: ${m.skip_events} skips (max ${m.max_skip}fl)`
                    )
                    .join(' · ')}
                </span>
              </div>
            </div>
          )}
          <div className="grid-responsive">
            {Object.entries(elevators).map(([carId, data]) => {
              return (
              <div
                key={carId}
                className={`elevator-card fade-in ${data.motion === 'offline' ? 'elevator-offline' : ''}`}
              >
                <div className="elevator-header">
                  <h2 className="elevator-title">Car {carId}</h2>
                  <div className="elevator-header-actions">
                    {data.service_direction && data.service_direction !== 'none' && (
                      <span className={`service-direction-arrow ${data.service_direction}`}>
                        {data.service_direction === 'up' ? '↑' : data.service_direction === 'down' ? '↓' : '↕'}
                      </span>
                    )}
                    <span className={`status-badge ${getMotionBadgeClass(data.motion, data.is_parking, data.door)}`}>
                      {getStatusText(data.motion, data.is_parking, data.door)}
                    </span>
                    <button
                      className="history-link-btn"
                      onClick={() => navigate(`/analytics/history?car=${carId}`)}
                      title="View history"
                    >
                      <span className="material-symbols-outlined">history</span>
                    </button>
                  </div>
                </div>


                <div className="elevator-body">
                  <div className="floor-display">
                    <div className="floor-label">Current Floor</div>
                    <div className="floor-number">
                      {data.floor !== null ? data.floor : '—'}
                    </div>
                  </div>

                  <div className="elevator-details">
                    <div className="detail-item">
                      <div className="detail-label">Door</div>
                      <div className="detail-value">
                        <span className={`direction-indicator door-${data.door}`}>
                          <span className="material-symbols-outlined">{getDoorStatusIcon(data.door)}</span>
                        </span>
                        <span className="direction-text">{formatMotion(data.door)}</span>
                      </div>
                    </div>

                    <div className="detail-item">
                      <div className="detail-label">Motion</div>
                      <div className="detail-value">
                        <span className="direction-indicator">
                          {data.direction && data.motion === 'moving' ? getDirectionIcon(data.direction) : getMotionIcon(data.motion)}
                        </span>
                        <span className="direction-text">{getMotionDetail(data.motion)}</span>
                      </div>
                    </div>
                  </div>

                  {(data.is_independent_service || data.is_safe_mode || data.is_maintenance || data.is_watchdog || data.is_fire_recall || data.is_firefighter) && (
                    <div className="independent-service-banner">
                      {data.is_independent_service && (
                        <span className="status-badge independent">Independent</span>
                      )}
                      {data.is_safe_mode && (
                        <span className="status-badge safe-mode">Safe Mode</span>
                      )}
                      {data.is_fire_recall && (
                        <span className="status-badge fire">Fire Recall</span>
                      )}
                      {data.is_firefighter && (
                        <span className="status-badge fire">Firefighter Control</span>
                      )}
                      {data.is_maintenance && !data.is_fire_recall && !data.is_firefighter && (
                        <span className="status-badge maintenance">Maintenance</span>
                      )}
                      {data.is_watchdog && (
                        <span className="status-badge watchdog">FD WDOG</span>
                      )}
                    </div>
                  )}

                  {/* Floor Selections */}
                  <div className="floor-selections">
                    <div className="selections-label">Selected Floors</div>
                    <div className="floor-chips">
                      {floorSelections[carId]?.map(floor => (
                        <span
                          key={floor}
                          className="floor-chip selection"
                        >
                          {floor}
                        </span>
                      ))}
                      {Object.keys(clearingSelections[carId] || {}).map(floor => {
                        const f = parseInt(floor);
                        if (floorSelections[carId]?.includes(f)) return null;
                        return (
                          <span key={`clearing-${f}`} className="floor-chip selection pending">
                            {f}
                          </span>
                        );
                      })}
                    </div>
                  </div>

                  {/* Predicted Dispatch */}
                  <div className="floor-selections">
                    <div className="selections-label">Hall Calls (Predicted)</div>
                    <div className="prediction-chips">
                      {predictionsByCar[carId].map(pred => (
                        <span
                          key={pred.key}
                          className={`prediction-chip ${pred.direction} ${pred.isPending ? 'pending' : ''}`}
                        >
                          <span className="pred-floor">{pred.direction === 'up' ? '↑' : '↓'}{pred.floor}</span>
                          <span className="pred-eta">{Math.round(pred.remainingEta)}s</span>
                          <span className="pred-confidence">{Math.round(pred.confidence * 100)}%</span>
                        </span>
                      ))}
                    </div>
                  </div>
                </div>

                {/* Alert Banner at Bottom */}
                {carAlerts[carId] && (
                  <div className={`elevator-alert ${carAlerts[carId].type}`}>
                    <span className="material-symbols-outlined alert-icon">
                      {carAlerts[carId].type === 'door_held' ? 'door_open' : 'add_circle'}
                    </span>
                    <span className="alert-message">{carAlerts[carId].message}</span>
                  </div>
                )}
              </div>
            )})}
          </div>

          {/* Quick Access ETAs - merged real + virtual countdowns */}
          {hasQuickAccess && (
            <div className="quick-access-section">
              <h3 className="quick-access-header">
                <span className="material-symbols-outlined">schedule</span>
                Quick Access ETAs
              </h3>
              <div className="quick-access-grid">
                {/* Bank 1 */}
                {quickAccessByFloor[1].length > 0 && (
                  <div className="quick-access-bank">
                    <div className="quick-access-bank-label">Bank 1</div>
                    <div className="quick-access-rows">
                      {quickAccessByFloor[1].map((floorData) => (
                        <div key={`qa1-${floorData.floor}`} className="quick-access-row">
                          <span className="quick-access-floor">F{floorData.floor}</span>
                          {/* UP pill */}
                          {floorData.up && (
                            <span className={`quick-access-pill up ${floorData.up.isActive ? 'active' : ''} ${floorData.up.isPending ? 'pending' : ''}`}>
                              <span className="pill-direction">↑</span>
                              <span className="pill-seconds">
                                {floorData.up.isPending ? '✓' : `${floorData.up.seconds}s`}
                              </span>
                            </span>
                          )}
                          {/* UP car pill - only for active calls with confirmed car */}
                          {floorData.up?.isActive && floorData.up?.car && (
                            <span className="quick-access-car-pill">C{floorData.up.car}</span>
                          )}
                          {/* DOWN pill */}
                          {floorData.down && (
                            <span className={`quick-access-pill down ${floorData.down.isActive ? 'active' : ''} ${floorData.down.isPending ? 'pending' : ''}`}>
                              <span className="pill-direction">↓</span>
                              <span className="pill-seconds">
                                {floorData.down.isPending ? '✓' : `${floorData.down.seconds}s`}
                              </span>
                            </span>
                          )}
                          {/* DOWN car pill - only for active calls with confirmed car */}
                          {floorData.down?.isActive && floorData.down?.car && (
                            <span className="quick-access-car-pill">C{floorData.down.car}</span>
                          )}
                          {/* Alert - only for active predictions */}
                          {((floorData.up?.isActive && floorData.up?.alert) || (floorData.down?.isActive && floorData.down?.alert)) && (
                            <span className="quick-access-alert">
                              {floorData.up?.alert || floorData.down?.alert}
                            </span>
                          )}
                        </div>
                      ))}
                    </div>
                  </div>
                )}
                {/* Bank 2 */}
                {quickAccessByFloor[2].length > 0 && (
                  <div className="quick-access-bank bank2">
                    <div className="quick-access-bank-label">Bank 2</div>
                    <div className="quick-access-rows">
                      {quickAccessByFloor[2].map((floorData) => (
                        <div key={`qa2-${floorData.floor}`} className="quick-access-row">
                          <span className="quick-access-floor">F{floorData.floor}</span>
                          {/* UP pill */}
                          {floorData.up && (
                            <span className={`quick-access-pill up ${floorData.up.isActive ? 'active' : ''} ${floorData.up.isPending ? 'pending' : ''}`}>
                              <span className="pill-direction">↑</span>
                              <span className="pill-seconds">
                                {floorData.up.isPending ? '✓' : `${floorData.up.seconds}s`}
                              </span>
                            </span>
                          )}
                          {/* UP car pill - only for active calls with confirmed car */}
                          {floorData.up?.isActive && floorData.up?.car && (
                            <span className="quick-access-car-pill">C{floorData.up.car}</span>
                          )}
                          {/* DOWN pill */}
                          {floorData.down && (
                            <span className={`quick-access-pill down ${floorData.down.isActive ? 'active' : ''} ${floorData.down.isPending ? 'pending' : ''}`}>
                              <span className="pill-direction">↓</span>
                              <span className="pill-seconds">
                                {floorData.down.isPending ? '✓' : `${floorData.down.seconds}s`}
                              </span>
                            </span>
                          )}
                          {/* DOWN car pill - only for active calls with confirmed car */}
                          {floorData.down?.isActive && floorData.down?.car && (
                            <span className="quick-access-car-pill">C{floorData.down.car}</span>
                          )}
                          {/* Alert - only for active predictions */}
                          {((floorData.up?.isActive && floorData.up?.alert) || (floorData.down?.isActive && floorData.down?.alert)) && (
                            <span className="quick-access-alert">
                              {floorData.up?.alert || floorData.down?.alert}
                            </span>
                          )}
                        </div>
                      ))}
                    </div>
                  </div>
                )}
              </div>
            </div>
          )}

          </>
          } />
        </Routes>
      </main>
    </div>
  );
}

export default App;
