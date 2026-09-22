import React, { useState, useEffect } from 'react';
import { useParams, useNavigate, useSearchParams } from 'react-router-dom';
import './Analytics.css';

function Analytics() {
  const { tab } = useParams();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();

  // Get active tab from URL, default to 'overview'
  const activeTab = tab || 'overview';

  const [stats, setStats] = useState(null);
  const [floorPopularity, setFloorPopularity] = useState([]);
  const [floorPairs, setFloorPairs] = useState([]);
  const [hourlyStops, setHourlyStops] = useState([]);
  const [anomalies, setAnomalies] = useState(null);
  const [doorRetrySequences, setDoorRetrySequences] = useState(null);
  const [hallCallPopularity, setHallCallPopularity] = useState(null);
  const [floorSelections, setFloorSelections] = useState(null);
  const [waitTimeStats, setWaitTimeStats] = useState(null);
  const [waitTimeByHour, setWaitTimeByHour] = useState({});
  const [predictionAccuracy, setPredictionAccuracy] = useState(null);
  const [predictionOutcomes, setPredictionOutcomes] = useState(null);
  const [methodAccuracy, setMethodAccuracy] = useState(null);
  const [methodOutcomes, setMethodOutcomes] = useState(null);
  const [methodSubTab, setMethodSubTab] = useState('overview');
  const [carTiming, setCarTiming] = useState(null);
  const [successMetrics, setSuccessMetrics] = useState(null);
  const [predictionDetail, setPredictionDetail] = useState(null);
  const [expandedRowKey, setExpandedRowKey] = useState(null);  // Track by unique key, not index
  const expandedRowKeyRef = React.useRef(null);  // Ref for interval callback
  const frozenDetailRef = React.useRef(null);  // Frozen copy of detail to prevent re-render during text selection
  const [detailKey, setDetailKey] = React.useState(0);  // Key to force detail re-render only when needed
  const [detailLoading, setDetailLoading] = useState(false);
  const [elevatorHistory, setElevatorHistory] = useState(null);
  const [historyCarFilters, setHistoryCarFilters] = useState(['1', '2', '3', '4']);
  const [historyEventFilters, setHistoryEventFilters] = useState(['stops', 'selections', 'hallcalls', 'parked', 'independent', 'safe_mode', 'maintenance', 'watchdog']);
  const [outcomesCarFilter, setOutcomesCarFilter] = useState(['1', '2', '3', '4']);  // Filter for Recent Outcomes table
  const [outcomesQualityFilter, setOutcomesQualityFilter] = useState('all');  // 'all', 'good', 'bad'
  const [outcomesDisplayLimit, setOutcomesDisplayLimit] = useState(20);  // How many outcomes to show
  const [historyDisplayLimit, setHistoryDisplayLimit] = useState(100);  // How many history events to show
  const [loading, setLoading] = useState(true);
  const [hasLoadedOnce, setHasLoadedOnce] = useState(false);
  const [error, setError] = useState(null);
  const [period, setPeriod] = useState('24h');
  const [influxUrl, setInfluxUrl] = useState(null);
  const [clearingPredictions, setClearingPredictions] = useState(false);
  const [clearResult, setClearResult] = useState(null);

  // Use same origin - nginx proxies /api/* to analytics container internally
  const apiUrl = window.location.origin;

  // Handle car filter from URL query param (e.g., ?car=4)
  useEffect(() => {
    const carFilter = searchParams.get('car');
    if (carFilter && activeTab === 'history') {
      setHistoryCarFilters([carFilter]);
    }
  }, [searchParams, activeTab]);

  // Helper to change tabs via URL
  const setActiveTab = (newTab) => {
    navigate(`/analytics/${newTab}`)
  };

  // Load InfluxDB URL from settings
  useEffect(() => {
    const loadInfluxUrl = async () => {
      try {
        const response = await fetch(`${apiUrl}/api/settings`);
        if (response.ok) {
          const config = await response.json();
          // Use the full InfluxDB URL from settings and normalize it
          let url = config.influxdb?.url;
          if (url && !url.startsWith('http://') && !url.startsWith('https://')) {
            url = `https://${url}`;
          }
          setInfluxUrl(url);
        }
      } catch (err) {
        console.error('Error loading InfluxDB URL:', err);
      }
    };
    loadInfluxUrl();
  }, [apiUrl]);

  useEffect(() => {
    // Reset display limits when period changes
    setOutcomesDisplayLimit(20);
    setHistoryDisplayLimit(100);
    fetchAnalytics(true); // Initial load
    // Refresh every 30 seconds
    const interval = setInterval(() => fetchAnalytics(false), 30000);
    return () => clearInterval(interval);
  }, [period]);

  // Fetch elevator history when tab is active or period changes
  useEffect(() => {
    if (activeTab === 'history') {
      fetchElevatorHistory();
    }
  }, [activeTab, period]);


  const fetchElevatorHistory = async () => {
    try {
      const historyRes = await fetch(`${apiUrl}/api/elevator-history?period=${period}&limit=500`);
      if (historyRes.ok) {
        const historyData = await historyRes.json();
        setElevatorHistory(historyData);
      }
    } catch (err) {
      console.error('Error fetching elevator history:', err);
    }
  };

  // Toggle a car filter (history page)
  const toggleCarFilter = (carId) => {
    setHistoryCarFilters(prev =>
      prev.includes(carId)
        ? prev.filter(c => c !== carId)
        : [...prev, carId]
    );
  };

  // Toggle a car filter (outcomes table)
  const toggleOutcomesCarFilter = (carId) => {
    setOutcomesCarFilter(prev =>
      prev.includes(carId)
        ? prev.filter(c => c !== carId)
        : [...prev, carId]
    );
  };

  // Toggle an event type filter
  const toggleEventFilter = (eventType) => {
    setHistoryEventFilters(prev =>
      prev.includes(eventType)
        ? prev.filter(e => e !== eventType)
        : [...prev, eventType]
    );
  };

  // Get event category for filtering
  const getEventCategory = (event) => {
    if (event.event_type === 'service_mode') {
      // Maintenance (Type 0x1f silenced, e.g. HW VID F)
      if (event.mode === 'maintenance' || event.mode === 'maintenance_cleared') return 'maintenance';
      // Watchdog (FD WDOG, Type 0x1f bit 3)
      if (event.mode === 'watchdog' || event.mode === 'watchdog_cleared') return 'watchdog';
      // Independent Service: key-toggled IS transitions
      if (event.mode === 'independent' || event.mode === 'normal') return 'independent';
      // Safe Mode + offline transitions
      return 'safe_mode';
    }
    if (event.event_type === 'selection') return 'selections';
    if (event.is_parked || event.reason?.includes('Parking')) return 'parked';
    if (event.reason?.includes('Hall call')) return 'hallcalls';
    return 'stops';
  };

  // Filter events based on current filters
  const filteredEvents = elevatorHistory?.events?.filter(event => {
    const carMatch = historyCarFilters.includes(event.car_id);
    const eventCategory = getEventCategory(event);
    const eventMatch = historyEventFilters.includes(eventCategory);
    return carMatch && eventMatch;
  }) || [];

  // Keep ref in sync with state for interval callback
  React.useEffect(() => {
    expandedRowKeyRef.current = expandedRowKey;
  }, [expandedRowKey]);

  const fetchAnalytics = async (isInitial = false) => {
    // Skip refresh if user has text selected or detail row is expanded
    if (!isInitial) {
      const selection = window.getSelection();
      if (selection && selection.toString().length > 0) {
        return; // Skip this refresh cycle - user is selecting text
      }
      if (expandedRowKeyRef.current) {
        return; // Skip this refresh cycle - detail row is open
      }
    }

    try {
      // Only show loading state on initial load, not background refreshes
      if (isInitial) {
        setLoading(true);
      }

      // Fetch overall stats
      const statsRes = await fetch(`${apiUrl}/api/stats?period=${period}`);
      if (!statsRes.ok) throw new Error('Failed to fetch stats');
      const statsData = await statsRes.json();
      setStats(statsData);

      // Fetch floor popularity
      const floorRes = await fetch(`${apiUrl}/api/floor-popularity?period=${period}&limit=15`);
      if (!floorRes.ok) throw new Error('Failed to fetch floor data');
      const floorData = await floorRes.json();
      setFloorPopularity(floorData.floors || []);

      // Fetch floor pairs
      const pairsRes = await fetch(`${apiUrl}/api/floor-pairs?period=${period}&limit=15`);
      if (!pairsRes.ok) throw new Error('Failed to fetch floor pairs');
      const pairsData = await pairsRes.json();
      setFloorPairs(pairsData.pairs || []);

      // Fetch stops by hour
      const hourlyRes = await fetch(`${apiUrl}/api/stops-by-hour?period=${period}`);
      if (!hourlyRes.ok) throw new Error('Failed to fetch hourly stops');
      const hourlyData = await hourlyRes.json();
      setHourlyStops(hourlyData.hourly_stops || []);

      // Fetch behavior anomalies
      const anomaliesRes = await fetch(`${apiUrl}/api/behavior-anomalies?period=${period}&threshold=1.5`);
      if (!anomaliesRes.ok) throw new Error('Failed to fetch anomalies');
      const anomaliesData = await anomaliesRes.json();
      setAnomalies(anomaliesData);

      // Fetch door retry sequences
      const doorRetryRes = await fetch(`${apiUrl}/api/door-retry-sequences?period=${period}`);
      if (doorRetryRes.ok) {
        const doorRetryData = await doorRetryRes.json();
        setDoorRetrySequences(doorRetryData);
      }

      // Fetch hall call popularity by direction (no limit - show all floors)
      const hallPopRes = await fetch(`${apiUrl}/api/hall-call-popularity?period=${period}`);
      if (hallPopRes.ok) {
        const hallPopData = await hallPopRes.json();
        setHallCallPopularity(hallPopData);
      }

      // Fetch floor selection popularity
      const selectRes = await fetch(`${apiUrl}/api/floor-selection-popularity?period=${period}&limit=10`);
      if (selectRes.ok) {
        const selectData = await selectRes.json();
        setFloorSelections(selectData);
      }

      // Fetch hall call wait time stats
      const waitRes = await fetch(`${apiUrl}/api/hall-call-wait-time?period=${period}`);
      if (waitRes.ok) {
        const waitData = await waitRes.json();
        setWaitTimeStats(waitData);
      }

      // Fetch wait time by hour (use longer period for hourly data)
      const waitHourPeriod = period === '1h' ? '24h' : period;
      const waitHourRes = await fetch(`${apiUrl}/api/hall-call-wait-time-by-hour?period=${waitHourPeriod}`);
      if (waitHourRes.ok) {
        const waitHourData = await waitHourRes.json();
        setWaitTimeByHour(waitHourData);
      }

      // Fetch prediction accuracy
      const predAccRes = await fetch(`${apiUrl}/api/prediction-accuracy?period=${period}`);
      if (predAccRes.ok) {
        const predAccData = await predAccRes.json();
        setPredictionAccuracy(predAccData);
      }

      // Fetch prediction outcomes
      const predOutRes = await fetch(`${apiUrl}/api/prediction-outcomes?period=${period}&limit=50`);
      if (predOutRes.ok) {
        const predOutData = await predOutRes.json();
        setPredictionOutcomes(predOutData);
      }

      // Fetch method-specific accuracy (eta_first, fs)
      const methodAccRes = await fetch(`${apiUrl}/api/method-accuracy?period=${period}`);
      if (methodAccRes.ok) {
        const methodAccData = await methodAccRes.json();
        // Only update if data changed
        setMethodAccuracy(prev => {
          if (JSON.stringify(prev) === JSON.stringify(methodAccData)) {
            return prev;
          }
          return methodAccData;
        });
      }

      // Fetch method-specific outcomes
      const methodOutRes = await fetch(`${apiUrl}/api/method-outcomes?period=${period}&limit=200`);
      if (methodOutRes.ok) {
        const methodOutData = await methodOutRes.json();
        // Only update if data has changed (compare first outcome timestamp)
        setMethodOutcomes(prev => {
          const prevFirst = prev?.outcomes?.[0]?.timestamp;
          const newFirst = methodOutData?.outcomes?.[0]?.timestamp;
          if (prevFirst === newFirst && prev?.outcomes?.length === methodOutData?.outcomes?.length) {
            return prev; // No change, keep existing reference
          }
          return methodOutData;
        });
      }

      // Fetch per-car timing data for ETA model view (both banks)
      const [bank1Res, bank2Res] = await Promise.all([
        fetch(`${apiUrl}/api/car-timing?bank=1`),
        fetch(`${apiUrl}/api/car-timing?bank=2`)
      ]);
      if (bank1Res.ok) {
        const bank1Data = await bank1Res.json();
        const merged = { ...bank1Data };
        if (bank2Res.ok) {
          const bank2Data = await bank2Res.json();
          merged.cars = { ...bank1Data.cars, ...bank2Data.cars };
        }
        setCarTiming(merged);
      }

      // Fetch success metrics (5s before service accuracy, ETA accuracy)
      const successRes = await fetch(`${apiUrl}/api/success-metrics?period=${period}&limit=100`);
      if (successRes.ok) {
        const successData = await successRes.json();
        setSuccessMetrics(successData);
      }

      setError(null);
    } catch (err) {
      console.error('Analytics fetch error:', err);
      setError(err.message);
    } finally {
      if (isInitial) {
        setLoading(false);
        setHasLoadedOnce(true);
      }
    }
  };

  // Clear all prediction data and restart services
  const clearPredictions = async () => {
    if (!window.confirm('Clear all prediction data? This will delete prediction history and restart the predictor.')) {
      return;
    }

    setClearingPredictions(true);
    setClearResult(null);

    try {
      const response = await fetch(`${apiUrl}/api/predictions/clear`, {
        method: 'POST',
      });

      const result = await response.json();

      if (response.ok) {
        setClearResult({ success: true, message: result.message });
        // Refresh data after a short delay to let services restart
        setTimeout(() => {
          fetchAnalytics(false);
          setClearResult(null);
        }, 3000);
      } else {
        setClearResult({ success: false, message: result.error || result.message });
      }
    } catch (err) {
      setClearResult({ success: false, message: err.message });
    } finally {
      setClearingPredictions(false);
    }
  };

  const formatNumber = (num) => {
    return new Intl.NumberFormat().format(Math.round(num));
  };

  const formatDuration = (seconds) => {
    if (seconds < 60) return `${seconds.toFixed(1)}s`;
    const minutes = Math.floor(seconds / 60);
    const secs = Math.round(seconds % 60);
    return `${minutes}m ${secs}s`;
  };

  const formatStateName = (state) => {
    // Format state names for better readability
    const stateMap = {
      'leveling': 'Leveling',
      'moving': 'Moving',
      'stopped': 'Stopped',
      'slowing': 'Slowing',
      'aligning': 'Aligning',
      'door_locked': 'Door Locked',
      'door_open': 'Door Open',
      'door_closed': 'Door Closed'
    };
    return stateMap[state] || state.replace(/_/g, ' ').replace(/\b\w/g, l => l.toUpperCase());
  };

  // Helper to determine if a prediction is "bad"
  // Bad = 1) wrong car at 2s, 2) has alerts, 3) any ETA error > 5s
  const isBadPrediction = (outcome) => {
    // 1. Wrong car selected at 2s (first_correct_window > 2 or null/-1)
    // If first_correct is 0, 2, or any value <= 2, prediction was correct by 2s
    const firstCorrect = outcome.eta_first_first_correct;
    if (firstCorrect === null || firstCorrect === undefined || firstCorrect < 0 || firstCorrect > 2) return true;

    // 2. Has alerts
    if (outcome.alert_count > 0) return true;

    // 3. Any of the three ETA samples have error > 5s (use 2s window as first sample)
    const initialError = Math.abs(outcome.eta_at_2s_error ?? outcome.initial_eta_error ?? 0);
    const midError = Math.abs(outcome.mid_eta_error || 0);
    const finalError = Math.abs(outcome.final_eta_error_corrected || 0);
    if (initialError > 5 || midError > 5 || finalError > 5) return true;

    return false;
  };

  // Track mouse position to distinguish clicks from text selection drags
  const mouseDownPos = React.useRef(null);
  const handleRowMouseDown = (e) => {
    mouseDownPos.current = { x: e.clientX, y: e.clientY };
  };

  // Fetch prediction detail (inline, expands below clicked row)
  // Uses unique key (timestamp+floor+direction) to track expanded row
  // Suppress if user was selecting text (drag-select)
  const fetchPredictionDetail = async (outcome, clickEvent) => {
    // Check if user dragged (text selection) rather than clicked
    const selection = window.getSelection();
    if (selection && selection.toString().length > 0) {
      return; // User selected text, don't expand
    }

    // Check if mouse moved significantly (indicates drag attempt, e.g., trying to select)
    if (mouseDownPos.current && clickEvent) {
      const dx = Math.abs(clickEvent.clientX - mouseDownPos.current.x);
      const dy = Math.abs(clickEvent.clientY - mouseDownPos.current.y);
      if (dx > 5 || dy > 5) {
        return; // Mouse moved, likely a selection drag
      }
    }
    const rowKey = `${outcome.timestamp}_${outcome.floor}_${outcome.direction}`;
    // If clicking same row, toggle off
    if (expandedRowKey === rowKey && predictionDetail) {
      frozenDetailRef.current = null;
      setPredictionDetail(null);
      setExpandedRowKey(null);
      return;
    }
    setExpandedRowKey(rowKey);
    setDetailLoading(true);
    try {
      // Include bank parameter to disambiguate when same floor/direction exists in multiple banks
      const bankParam = outcome.bank ? `&bank=${outcome.bank}` : '';
      const res = await fetch(
        `${apiUrl}/api/prediction-detail?timestamp=${encodeURIComponent(outcome.timestamp)}&floor=${outcome.floor}&direction=${outcome.direction}${bankParam}`
      );
      if (res.ok) {
        const data = await res.json();
        frozenDetailRef.current = JSON.parse(JSON.stringify(data));  // Deep copy to prevent mutation
        setDetailKey(k => k + 1);  // Increment key to signal new detail
        setPredictionDetail(data);
      } else {
        console.error('Failed to fetch prediction detail');
        setPredictionDetail({ error: 'Failed to load details' });
      }
    } catch (err) {
      console.error('Error fetching prediction detail:', err);
      setPredictionDetail({ error: err.message });
    } finally {
      setDetailLoading(false);
    }
  };

  // Prediction Detail Inline Component (no modal - just expands on page)
  // Uses frozenDetailRef to prevent re-renders during text selection
  // Memoized based on detailKey so it only re-renders when new detail is loaded
  const PredictionDetailInline = React.useMemo(() => {
    // Use frozen detail to prevent re-renders when parent updates
    const detail = frozenDetailRef.current || predictionDetail;
    if (!detail) return null;

    const { analysis, decision, error } = detail;

    // Generate short ID from timestamp for easy reference (last 6 hex digits)
    const predictionId = decision?.timestamp
      ? Math.floor(decision.timestamp * 1000).toString(16).slice(-6).toUpperCase()
      : '------';

    const copyPredictionId = () => {
      navigator.clipboard.writeText(predictionId);
    };

    return (
      <div className="prediction-detail-inline">
        <div className="detail-header">
          <h3>
            Prediction Analysis: F{decision?.floor} {decision?.direction?.toUpperCase()}
            <span className="prediction-id" title="Click to copy ID" onClick={copyPredictionId}>#{predictionId}</span>
          </h3>
          <button className="detail-close" onClick={() => { frozenDetailRef.current = null; setPredictionDetail(null); setExpandedRowKey(null); }}>× Close</button>
        </div>

        {error ? (
          <div className="detail-body" onMouseDown={(e) => e.stopPropagation()} onClick={(e) => e.stopPropagation()}>
            <p className="error-message">{error}</p>
          </div>
        ) : (
          <div className="detail-body" onMouseDown={(e) => e.stopPropagation()} onClick={(e) => e.stopPropagation()}>
              {/* Summary */}
              <div className="analysis-summary">
                <div className={`summary-badge ${decision?.final_correct ? 'correct' : 'incorrect'}`}>
                  {decision?.final_correct ? '✓ Correct' : '✗ Incorrect'}
                </div>
                <p>{analysis?.summary}</p>
                <p className="actual-result">
                  <strong>Actual:</strong> Car {decision?.actual_car} served in {decision?.actual_wait_time?.toFixed(1)}s
                </p>
                {decision?.override_triggered && (
                  <p className="override-result">
                    <strong>Override:</strong> Car {decision?.override_car} detected at @{decision?.override_window}s window
                  </p>
                )}
                {decision?.alerts && decision.alerts.length > 0 && (
                  <div className="alerts-section">
                    <h4>Alerts During Tracking ({decision.alerts.length})</h4>
                    <ul className="alerts-list">
                      {decision.alerts.map((alert, idx) => (
                        <li key={idx} className={`alert-item ${alert.severity || 'warning'}`}>
                          <span className="material-symbols-outlined">warning</span>
                          <span className="alert-message">
                            Car {alert.car_id}: {alert.message}
                          </span>
                          <span className="alert-time">
                            {new Date(alert.timestamp * 1000).toLocaleTimeString()}
                          </span>
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
              </div>

              {/* Window-by-window analysis */}
              {analysis?.windows?.map((window, idx) => {
                const actualWait = decision?.actual_wait_time;
                const isLast = idx === analysis.windows.length - 1;
                const predictedEta = window.eta_first_predicted_eta;
                const actualRemaining = actualWait != null ? Math.max(0, actualWait - window.window_seconds) : null;
                const etaError = (predictedEta != null && actualRemaining != null) ? predictedEta - actualRemaining : null;
                const isOverrideWindow = decision?.override_triggered && window.window_seconds === decision?.override_window;
                return (
                <div key={idx} className={`window-analysis ${isOverrideWindow ? 'override-window' : ''}`}>
                  <h4>
                    At {window.window_seconds}s
                    {window.window_seconds === 0 ? ' (initial)' : ''}
                    {isLast ? ' (final)' : ''}
                    {isOverrideWindow && (
                      <span className="override-indicator" title={`Override: Car ${decision.pre_override_car} → Car ${decision.override_car} (slowing at floor)`}>
                        OVERRIDE
                      </span>
                    )}
                    {window.predicted_car == null && (
                      <span className="no-candidates-indicator" title={window.reason || 'No valid candidates at this window'}>
                        NO PICK
                      </span>
                    )}
                    {predictedEta != null && actualRemaining != null && (() => {
                      // Negate so positive = late (actual > predicted)
                      const err = -1 * etaError;
                      const cls = err > 10 ? 'late-bad' : err > 0 ? 'late' : Math.abs(err) <= 2 ? 'accurate' : 'early';
                      return (
                        <span className="eta-variance">
                          <span className="predicted-eta">ETA: {predictedEta.toFixed(1)}s</span>
                          <span className="actual-remaining">Remaining: {actualRemaining.toFixed(1)}s</span>
                          <span className={`eta-error ${cls}`}>
                            ({err > 0 ? '+' : ''}{err.toFixed(1)}s)
                          </span>
                        </span>
                      );
                    })()}
                  </h4>
                  {(window.hall_calls_up?.length > 0 || window.hall_calls_down?.length > 0) && (
                    <div className="window-hall-calls">
                      {window.hall_calls_up?.length > 0 && (
                        <span className="hall-calls-badge up">↑ {window.hall_calls_up.join(', ')}</span>
                      )}
                      {window.hall_calls_down?.length > 0 && (
                        <span className="hall-calls-badge down">↓ {window.hall_calls_down.join(', ')}</span>
                      )}
                    </div>
                  )}

                  <table className="car-state-table">
                    <thead>
                      <tr>
                        <th>Car</th>
                        <th>Floor</th>
                        <th>State</th>
                        <th>Door</th>
                        <th>ETA</th>
                        <th>ETA Pick</th>
                      </tr>
                    </thead>
                    <tbody>
                      {window.cars?.map(car => {
                        const isETAPick = car.car_id === window.eta_first_predicted_car;
                        const isActual = car.car_id === decision?.actual_car;
                        return (
                        <tr key={car.car_id} className={isActual ? 'actual-car-row' : ''}>
                          <td className="car-cell">
                            Car {car.car_id}
                            {isActual && <span className="actual-badge">✓</span>}
                          </td>
                          <td className="floor-cell">F{car.floor}</td>
                          <td className="state-cell">
                            <div className="state-info">
                              <span className="motion-state">
                                {car.motion || 'unknown'}
                                {car.direction && <span className="travel-dir"> {car.direction === 'up' ? '↑' : '↓'}</span>}
                              </span>
                              {car.service_direction && car.service_direction !== 'none' && (
                                <span className={`svc-dir-badge ${car.service_direction}`}>
                                  Svc: {car.service_direction === 'up' ? '↑' : '↓'}
                                </span>
                              )}
                              {car.selections && car.selections.length > 0 && (
                                <span className="selections-badge" title={`Floors: ${car.selections.join(', ')}`}>
                                  Sel: {car.selections.join(',')}
                                </span>
                              )}
                              {car.eta_breakdown?.prior_commitment?.committed_calls?.length > 0 && (
                                <span className="predicted-halls-badge" title="Other predicted hall calls for this car">
                                  Pred: {car.eta_breakdown.prior_commitment.committed_calls.map(c => `F${c[0]}${c[1] === 'up' ? '↑' : '↓'}`).join(',')}
                                </span>
                              )}
                              {car.stop_reason && (
                                <span className={`stop-reason-badge ${car.stop_reason.type}`} title={`Stopped for ${car.stop_reason.type === 'hall_call' ? 'hall call' : 'selection'} at F${car.stop_reason.floor}`}>
                                  Stop: {car.stop_reason.type === 'hall_call' ? `HC${car.stop_reason.direction === 'up' ? '↑' : '↓'}` : 'Sel'}
                                </span>
                              )}
                              {car.is_parking && (
                                <span className="parking-badge" title="Car is heading to parking position">
                                  Parking
                                </span>
                              )}
                            </div>
                          </td>
                          <td className={`door-cell ${car.door || 'unknown'}`}>
                            {car.door || '—'}
                          </td>
                          <td className={`score-cell eta ${car.eta_score != null ? (car.eta_score > -15 ? 'high' : car.eta_score > -30 ? 'medium' : 'low') : ''}`}>
                            {car.eta_breakdown?.total != null ? `${car.eta_breakdown.total.toFixed(1)}s` : '—'}
                          </td>
                          <td className="pick-cell">
                            {isOverrideWindow && car.car_id === decision?.override_car ? (
                              <span className="pick-badge override" title={`Override: TKE dispatched Car ${decision.override_car} (slowing at floor with matching svc_dir)`}>
                                OVERRIDE
                              </span>
                            ) : isOverrideWindow && car.car_id === decision?.pre_override_car ? (
                              <span className="pick-badge eta overridden" title={`Was ETA pick but overridden by Car ${decision.override_car}`}>
                                {car.eta_breakdown?.total?.toFixed(1)}s
                              </span>
                            ) : isETAPick && (
                              <span className={`pick-badge eta ${window.eta_first_correct ? 'correct' : 'incorrect'}`}>
                                {window.eta_first_predicted_eta?.toFixed(1)}s
                                {window.confidence != null && <span className="confidence-inline">{Math.round(window.confidence * 100)}%</span>}
                                <span className="hall-call-target">F{decision?.floor}{decision?.direction === 'up' ? '↑' : '↓'}</span>
                              </span>
                            )}
                          </td>
                        </tr>
                        );
                      })}
                    </tbody>
                  </table>

                  {/* ETA Breakdown per car */}
                  {window.cars?.some(c => c.eta_breakdown) && (
                    <div className="eta-breakdown-section">
                      <h5>ETA Breakdown by Car</h5>
                      <table className="data-table eta-breakdown-table">
                        <thead>
                          <tr>
                            <th>Component</th>
                            {window.cars.map(car => (
                              <th key={car.car_id} className={car.car_id === window.eta_first_predicted_car ? 'eta-pick-col' : ''}>
                                Car {car.car_id}
                                {car.car_id === window.eta_first_predicted_car && <span className="pick-indicator"> *</span>}
                              </th>
                            ))}
                          </tr>
                        </thead>
                        <tbody>
                          {/* Chronological order: Startup → Door → Reversal (travel + stops) → Travel → Stops (each) → Arrival */}

                          {/* 1. Startup - only if any car is truly idle */}
                          {window.cars.some(car => car.eta_breakdown?.startup) && (
                          <tr>
                            <td className="metric-label">Startup</td>
                            {window.cars.map(car => {
                              const bd = car.eta_breakdown;
                              return (
                                <td key={car.car_id} className="timing-value" title={bd?.startup ? bd.startup.reason : ''}>
                                  {bd?.startup?.delay != null ? `${bd.startup.delay.toFixed(1)}s` : '—'}
                                </td>
                              );
                            })}
                          </tr>
                          )}

                          {/* 2. Door - only if any car has door time AND not at call floor (those show after Arrival) */}
                          {window.cars.some(car => car.eta_breakdown?.door?.time > 0 && !car.eta_breakdown?.door?.reason?.includes('at call floor')) && (
                          <tr>
                            <td className="metric-label">Door close</td>
                            {window.cars.map(car => {
                              const bd = car.eta_breakdown;
                              const isAtCallFloor = bd?.door?.reason?.includes('at call floor');
                              return (
                                <td key={car.car_id} className="timing-value" title={bd?.door && !isAtCallFloor ? `${bd.door.door_state}: open ${bd.door.open_time}s + dwell ${bd.door.dwell_time}s + close ${bd.door.close_time}s` : ''}>
                                  {bd?.door?.time != null && bd.door.time > 0 && !isAtCallFloor ? `${bd.door.time.toFixed(1)}s` : '—'}
                                  {bd?.door?.door_state && bd.door.door_state !== 'closed' && !isAtCallFloor && <span className="eta-detail"> ({bd.door.door_state})</span>}
                                </td>
                              );
                            })}
                          </tr>
                          )}

                          {/* 3. Reversal section - only if any car has reversal */}
                          {window.cars.some(car => car.eta_breakdown?.reversal) && (<>
                          <tr className="section-header-row">
                            <td className="metric-label eta-section-label">Reversal</td>
                            {window.cars.map(car => {
                              const bd = car.eta_breakdown;
                              return (
                                <td key={car.car_id} className={`timing-value ${bd?.reversal ? 'timing-deviant' : ''}`} title={bd?.reversal ? `${bd.reversal.type}: ${bd.reversal.reason || `to F${bd.reversal.furthest_floor}`}` : ''}>
                                  {bd?.reversal?.reversal_total != null ? <strong>{bd.reversal.reversal_total.toFixed(1)}s</strong> : '—'}
                                  {bd?.reversal?.furthest_floor != null && <span className="eta-detail"> (→F{bd.reversal.furthest_floor})</span>}
                                </td>
                              );
                            })}
                          </tr>
                          <tr>
                            <td className="metric-label eta-sub-label">┗ Travel</td>
                            {window.cars.map(car => {
                              const rev = car.eta_breakdown?.reversal;
                              return (
                                <td key={car.car_id} className="timing-value">
                                  {rev?.reversal_travel_time != null ? `${rev.reversal_travel_time.toFixed(1)}s` : '—'}
                                  {rev?.reversal_distance != null && <span className="eta-detail"> ({rev.reversal_distance}fl)</span>}
                                </td>
                              );
                            })}
                          </tr>
                          {/* Reversal stops - one row per stop */}
                          {(() => {
                            const allRevStops = new Set();
                            window.cars.forEach(car => {
                              (car.eta_breakdown?.reversal?.stops_detail || []).forEach(s => allRevStops.add(s.floor));
                            });
                            return [...allRevStops].sort((a, b) => a - b).map(floor => (
                              <tr key={`rev-stop-${floor}`}>
                                <td className="metric-label eta-sub-label">┗ Stop F{floor}</td>
                                {window.cars.map(car => {
                                  const stop = (car.eta_breakdown?.reversal?.stops_detail || []).find(s => s.floor === floor);
                                  return (
                                    <td key={car.car_id} className="timing-value" title={stop ? `Decel ${stop.decel}s + Open ${stop.door_open}s + Dwell ${stop.dwell}s + Close ${stop.door_close}s` : ''}>
                                      {stop ? `${stop.time.toFixed(1)}s` : '—'}
                                    </td>
                                  );
                                })}
                              </tr>
                            ));
                          })()}
                          </>)}

                          {/* 3b. Current Stop (if car is slowing/leveling at a different floor) */}
                          {window.cars.some(car => car.eta_breakdown?.current_stop) && (
                          <tr>
                            <td className="metric-label">Current Stop</td>
                            {window.cars.map(car => {
                              const cs = car.eta_breakdown?.current_stop;
                              return (
                                <td key={car.car_id} className="timing-value" title={cs ? `F${cs.floor}: ${cs.remaining_decel ? `Decel ${cs.remaining_decel}s + ` : ''}Open ${cs.door_open}s + Dwell ${cs.dwell}s + Close ${cs.door_close}s` : ''}>
                                  {cs?.time != null ? `${cs.time.toFixed(1)}s` : '—'}
                                  {cs && <span className="eta-detail"> (F{cs.floor})</span>}
                                </td>
                              );
                            })}
                          </tr>
                          )}

                          {/* 4. Travel */}
                          <tr>
                            <td className="metric-label">Travel</td>
                            {window.cars.map(car => {
                              const bd = car.eta_breakdown;
                              return (
                                <td key={car.car_id} className="timing-value" title={bd?.travel ? `${bd.travel.floors} floors × ${bd.travel.speed_per_floor?.toFixed(2)}s/floor (${bd.travel.distance_bucket})` : ''}>
                                  {bd?.travel?.time != null ? `${bd.travel.time.toFixed(1)}s` : '—'}
                                  {bd?.travel?.floors != null && <span className="eta-detail"> ({bd.travel.floors}fl)</span>}
                                </td>
                              );
                            })}
                          </tr>

                          {/* 5. Stops - each stop as its own row */}
                          {(() => {
                            const allStops = new Set();
                            window.cars.forEach(car => {
                              (car.eta_breakdown?.stops?.detail || []).forEach(s => allStops.add(s.floor));
                            });
                            const stopFloors = [...allStops].sort((a, b) => a - b);
                            if (stopFloors.length === 0) {
                              return (
                                <tr>
                                  <td className="metric-label">Stops</td>
                                  {window.cars.map(car => (
                                    <td key={car.car_id} className="timing-value">—</td>
                                  ))}
                                </tr>
                              );
                            }
                            return stopFloors.map(floor => (
                              <tr key={`stop-${floor}`}>
                                <td className="metric-label">Stop F{floor}</td>
                                {window.cars.map(car => {
                                  const stop = (car.eta_breakdown?.stops?.detail || []).find(s => s.floor === floor);
                                  return (
                                    <td key={car.car_id} className="timing-value" title={stop?.decel != null ? `Decel ${stop.decel}s + Open ${stop.door_open}s + Dwell ${stop.dwell}s + Close ${stop.door_close}s${stop.passenger_dest_dwell ? ` + Pax dest dwell ${stop.passenger_dest_dwell}s${stop.passenger_on_path ? ' (on-path conservative)' : ''}` : ''}` : ''}>
                                      {stop ? `${(stop.time + (stop.passenger_dest_dwell || 0)).toFixed(1)}s` : '—'}
                                      {stop && <span className="eta-detail"> ({stop.type === 'selection' ? 'sel' : 'hc'}){stop.passenger_dest_dwell ? ` +${stop.passenger_dest_dwell}s pax` : ''}</span>}
                                    </td>
                                  );
                                })}
                              </tr>
                            ));
                          })()}

                          {/* 6. Arrival */}
                          <tr>
                            <td className="metric-label">Arrival</td>
                            {window.cars.map(car => {
                              const bd = car.eta_breakdown;
                              return (
                                <td key={car.car_id} className="timing-value" title={bd?.arrival ? `Decel ${bd.arrival.deceleration}s + Door open ${bd.arrival.door_open}s` : ''}>
                                  {bd?.arrival?.time != null ? `${bd.arrival.time.toFixed(1)}s` : '—'}
                                </td>
                              );
                            })}
                          </tr>
                          {/* 6b. Door Opening - when car is at call floor with door opening */}
                          {window.cars.some(car => car.eta_breakdown?.door?.reason?.includes('at call floor')) && (
                          <tr>
                            <td className="metric-label">Door Opening</td>
                            {window.cars.map(car => {
                              const bd = car.eta_breakdown;
                              const isAtCallFloor = bd?.door?.reason?.includes('at call floor');
                              return (
                                <td key={car.car_id} className="timing-value" title={isAtCallFloor ? bd.door.reason : ''}>
                                  {isAtCallFloor && bd?.door?.time != null ? `${bd.door.time.toFixed(1)}s` : '—'}
                                </td>
                              );
                            })}
                          </tr>
                          )}
                          {/* 7. Prior Commitment - overhead from existing commitments */}
                          {window.cars.some(car => car.eta_breakdown?.prior_commitment?.total > 0) && (
                          <tr>
                            <td className="metric-label" title="Time to serve other predicted hall calls before this one">Other Predicted Hall Calls</td>
                            {window.cars.map(car => {
                              const pc = car.eta_breakdown?.prior_commitment;
                              const commits = pc?.committed_calls?.map(c => `F${c[0]} ${c[1]?.toUpperCase()}`).join(', ') || '';
                              return (
                                <td key={car.car_id} className="timing-value penalty-value" title={pc?.total > 0 ? `Commits: ${commits}` : ''}>
                                  {pc?.total > 0 ? `${pc.total.toFixed(1)}s` : '—'}
                                </td>
                              );
                            })}
                          </tr>
                          )}
                          {/* 8. Unknown Commitment - penalty when car svc_dir is set but destination unknown */}
                          {window.cars.some(car => car.eta_breakdown?.unknown_commitment) && (
                          <tr>
                            <td className="metric-label" title="Penalty for car with service direction set but destination unknown">Unk. Commit</td>
                            {window.cars.map(car => {
                              const unk = car.eta_breakdown?.unknown_commitment;
                              return (
                                <td key={car.car_id} className="timing-value penalty-value" title={unk ? `svc=${unk.service_direction}, est ${unk.estimated_floors}fl travel + dwell` : ''}>
                                  {unk?.total_penalty != null ? `${unk.total_penalty.toFixed(1)}s` : '—'}
                                </td>
                              );
                            })}
                          </tr>
                          )}
                          {/* 8b. Parking Bound - penalty when car heading to parking */}
                          {window.cars.some(car => car.eta_breakdown?.parking_bound) && (
                          <tr>
                            <td className="metric-label" title="Penalty for car heading to parking (is_parking flag or no visible reason)">Parking Bound</td>
                            {window.cars.map(car => {
                              const pb = car.eta_breakdown?.parking_bound;
                              return (
                                <td key={car.car_id} className="timing-value penalty-value" title={pb ? `F${pb.current_floor}→F${pb.estimated_destination}, +${pb.extra_floors}fl${pb.is_parking_flag ? ' (is_parking)' : ''}` : ''}>
                                  {pb?.total_penalty != null ? `${pb.total_penalty.toFixed(1)}s` : '—'}
                                </td>
                              );
                            })}
                          </tr>
                          )}
                          {/* 9. State Transition - remaining startup/accel when car just started moving */}
                          {window.cars.some(car => car.eta_breakdown?.state_transition) && (
                          <tr>
                            <td className="metric-label" title="Remaining startup+accel overhead from recently-started car">State Trans</td>
                            {window.cars.map(car => {
                              const st = car.eta_breakdown?.state_transition;
                              return (
                                <td key={car.car_id} className="timing-value penalty-value" title={st ? `${st.transition}: ${st.original_overhead?.toFixed(1)}s original - ${st.time_elapsed}s elapsed` : ''}>
                                  {st?.remaining_overhead != null ? `${st.remaining_overhead.toFixed(1)}s` : '—'}
                                </td>
                              );
                            })}
                          </tr>
                          )}
                          {/* 10. Slowing Adjustment - decel time spent while car decelerates */}
                          {window.cars.some(car => car.eta_breakdown?.slowing_adjustment) && (
                          <tr>
                            <td className="metric-label" title="Deceleration time already spent while car is slowing">Slowing Adj</td>
                            {window.cars.map(car => {
                              const sa = car.eta_breakdown?.slowing_adjustment;
                              return (
                                <td key={car.car_id} className="timing-value bonus-value" title={sa ? `${sa.transition}: ${sa.original_decel?.toFixed(1)}s decel - ${sa.time_elapsed}s elapsed` : ''}>
                                  {sa?.adjustment != null ? `${sa.adjustment.toFixed(1)}s` : '—'}
                                </td>
                              );
                            })}
                          </tr>
                          )}
                          <tr className="total-row">
                            <td className="metric-label"><strong>Total ETA</strong></td>
                            {window.cars.map(car => {
                              const bd = car.eta_breakdown;
                              return (
                                <td key={car.car_id} className="timing-value">
                                  <strong>{bd?.total != null ? `${bd.total.toFixed(1)}s` : '—'}</strong>
                                </td>
                              );
                            })}
                          </tr>
                          {/* Scoring Adjustments Section */}
                          {window.cars.some(car => car.eta_breakdown?.adjustments && Object.keys(car.eta_breakdown.adjustments).length > 0) && (
                          <>
                          <tr className="section-separator">
                            <td colSpan={window.cars.length + 1} className="section-label">Scoring Adjustments</td>
                          </tr>
                          {/* Moving Bonus */}
                          {window.cars.some(car => car.eta_breakdown?.adjustments?.moving_bonus) && (
                          <tr className="bonus-row">
                            <td className="metric-label" title="Bonus for car already moving toward call in correct direction">Moving Bonus</td>
                            {window.cars.map(car => {
                              const adj = car.eta_breakdown?.adjustments?.moving_bonus;
                              return (
                                <td key={car.car_id} className="timing-value bonus-value" title={adj?.reason || ''}>
                                  {adj?.bonus != null ? `+${adj.bonus.toFixed(1)}` : '—'}
                                </td>
                              );
                            })}
                          </tr>
                          )}
                          {/* At Floor Bonus */}
                          {window.cars.some(car => car.eta_breakdown?.adjustments?.at_floor_bonus) && (
                          <tr className="bonus-row">
                            <td className="metric-label" title="Bonus for car idle at the call floor">At Floor Bonus</td>
                            {window.cars.map(car => {
                              const adj = car.eta_breakdown?.adjustments?.at_floor_bonus;
                              return (
                                <td key={car.car_id} className="timing-value bonus-value" title={adj?.reason || ''}>
                                  {adj?.bonus != null ? `+${adj.bonus.toFixed(1)}` : '—'}
                                </td>
                              );
                            })}
                          </tr>
                          )}
                          {/* Parking Queue Bonus */}
                          {window.cars.some(car => car.eta_breakdown?.adjustments?.parking_queue_bonus) && (
                          <tr className="bonus-row">
                            <td className="metric-label" title="Bonus for position in F1 parking queue">Parking Queue</td>
                            {window.cars.map(car => {
                              const adj = car.eta_breakdown?.adjustments?.parking_queue_bonus;
                              return (
                                <td key={car.car_id} className="timing-value bonus-value" title={adj?.reason || ''}>
                                  {adj?.bonus != null ? `+${adj.bonus.toFixed(1)}` : '—'}
                                </td>
                              );
                            })}
                          </tr>
                          )}
                          {/* Dispatch Start Bonus */}
                          {window.cars.some(car => car.eta_breakdown?.adjustments?.dispatch_start_bonus) && (
                          <tr className="bonus-row">
                            <td className="metric-label" title="Bonus for car that just started moving toward call">Dispatch Start</td>
                            {window.cars.map(car => {
                              const adj = car.eta_breakdown?.adjustments?.dispatch_start_bonus;
                              return (
                                <td key={car.car_id} className="timing-value bonus-value" title={adj ? `${adj.prev_motion}→moving, svc=${adj.svc_dir}` : ''}>
                                  {adj?.bonus != null ? `+${adj.bonus.toFixed(1)}` : '—'}
                                </td>
                              );
                            })}
                          </tr>
                          )}
                          {/* Age Bonus */}
                          {window.cars.some(car => car.eta_breakdown?.adjustments?.age_bonus) && (
                          <tr className="bonus-row">
                            <td className="metric-label" title="Fairness bonus for calls waiting over 10s">Age Bonus</td>
                            {window.cars.map(car => {
                              const adj = car.eta_breakdown?.adjustments?.age_bonus;
                              return (
                                <td key={car.car_id} className="timing-value bonus-value" title={adj?.reason || ''}>
                                  {adj?.bonus != null ? `+${adj.bonus.toFixed(1)}` : '—'}
                                </td>
                              );
                            })}
                          </tr>
                          )}
                          {/* Load Penalty */}
                          {window.cars.some(car => car.eta_breakdown?.adjustments?.load_penalty) && (
                          <tr className="penalty-row">
                            <td className="metric-label" title="Penalty for cars with more passengers (selections)">Load Penalty</td>
                            {window.cars.map(car => {
                              const adj = car.eta_breakdown?.adjustments?.load_penalty;
                              return (
                                <td key={car.car_id} className="timing-value penalty-value" title={adj?.reason || ''}>
                                  {adj?.penalty != null ? `-${adj.penalty.toFixed(1)}` : '—'}
                                </td>
                              );
                            })}
                          </tr>
                          )}
                          {/* Detour Penalty */}
                          {window.cars.some(car => car.eta_breakdown?.adjustments?.detour_penalty) && (
                          <tr className="penalty-row">
                            <td className="metric-label" title="Penalty when call requires detour with passengers aboard">Detour Penalty</td>
                            {window.cars.map(car => {
                              const adj = car.eta_breakdown?.adjustments?.detour_penalty;
                              return (
                                <td key={car.car_id} className="timing-value penalty-value" title={adj?.reason || ''}>
                                  {adj?.penalty != null ? `-${adj.penalty.toFixed(1)}` : '—'}
                                </td>
                              );
                            })}
                          </tr>
                          )}
                          {/* Final Score */}
                          <tr className="score-row">
                            <td className="metric-label"><strong>Score</strong></td>
                            {window.cars.map(car => {
                              const isEtaPick = car.car_id === window.eta_first_predicted_car;
                              return (
                                <td key={car.car_id} className={`timing-value ${isEtaPick ? 'eta-pick-value' : ''}`}>
                                  <strong>{car.eta_score != null ? car.eta_score.toFixed(1) : '—'}</strong>
                                </td>
                              );
                            })}
                          </tr>
                          </>
                          )}
                        </tbody>
                      </table>
                    </div>
                  )}
                </div>
              );
              })}

              {/* State Changes */}
              {analysis?.state_changes?.length > 0 && (
                <div className="state-changes-section">
                  <h4>State Changes Detected</h4>
                  <ul>
                    {analysis.state_changes.map((change, idx) => (
                      <li key={idx}>
                        <strong>Car {change.car_id}</strong> at {change.window}s:
                        {change.changes.map((c, i) => (
                          <span key={i} className="change-item">{c}</span>
                        ))}
                      </li>
                    ))}
                  </ul>
                </div>
              )}

              {/* Root Cause */}
              {analysis?.root_cause && (
                <div className="root-cause-section">
                  <h4>Root Cause</h4>
                  <p>{analysis.root_cause}</p>
                </div>
              )}

              {/* Key Insight */}
              {analysis?.key_insight && (
                <div className="key-insight-section">
                  <h4>Key Insight</h4>
                  <p>{analysis.key_insight}</p>
                </div>
              )}
            </div>
          )}
        </div>
    );
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [detailKey]);  // Only re-render when detailKey changes (new detail loaded)

  if (loading && !stats) {
    return (
      <div className="analytics-loading">
        <div className="pulse">Loading analytics...</div>
      </div>
    );
  }

  if (error && !stats) {
    return (
      <div className="analytics-error">
        <span className="material-symbols-outlined">error</span>
        <p>Failed to load analytics: {error}</p>
        <button className="btn-primary" onClick={fetchAnalytics}>Retry</button>
      </div>
    );
  }

  const tabs = [
    { id: 'overview', label: 'Overview', icon: 'dashboard' },
    { id: 'history', label: 'History', icon: 'history' },
    { id: 'predictions', label: 'Dispatch Predictions', icon: 'psychology' },
    { id: 'hallcalls', label: 'Hall Calls', icon: 'call' },
    { id: 'selects', label: 'In-Cabin Selects', icon: 'dialpad' },
    { id: 'stops', label: 'Stops', icon: 'pin_drop' },
    { id: 'anomalies', label: 'Anomalies', icon: 'warning' }
  ];

  return (
    <div className="analytics">
      <div className="analytics-header">
        <div className="analytics-title-row">
          <h2>Elevator Analytics</h2>
        </div>
        <div className="period-selector">
          <button
            className={`period-btn ${period === '1h' ? 'active' : ''}`}
            onClick={() => setPeriod('1h')}
          >
            1 Hour
          </button>
          <button
            className={`period-btn ${period === '24h' ? 'active' : ''}`}
            onClick={() => setPeriod('24h')}
          >
            24 Hours
          </button>
          <button
            className={`period-btn ${period === '7d' ? 'active' : ''}`}
            onClick={() => setPeriod('7d')}
          >
            7 Days
          </button>
          <button
            className={`period-btn ${period === '30d' ? 'active' : ''}`}
            onClick={() => setPeriod('30d')}
          >
            30 Days
          </button>
        </div>
      </div>

      {/* Tab Bar */}
      <div className="analytics-tabs">
        {tabs.map(tab => (
          <button
            key={tab.id}
            className={`tab-btn ${activeTab === tab.id ? 'active' : ''}`}
            onClick={() => setActiveTab(tab.id)}
          >
            <span className="material-symbols-outlined">{tab.icon}</span>
            {tab.label}
          </button>
        ))}
        {influxUrl && (
          <a
            href={influxUrl}
            target="_blank"
            rel="noopener noreferrer"
            className="influxdb-link"
            title="Open InfluxDB for detailed data exploration"
          >
            InfluxDB
            <span className="material-symbols-outlined">open_in_new</span>
          </a>
        )}
      </div>

      {stats && (
        <div className="analytics-content">
          {/* Overview Tab */}
          {activeTab === 'overview' && (
            <>
              {/* Summary Cards */}
              <div className="stats-grid">
                <div className="stat-card">
                  <div className="stat-icon">
                    <span className="material-symbols-outlined">pin_drop</span>
                  </div>
                  <div className="stat-content">
                    <div className="stat-label">Total Stops</div>
                    <div className="stat-value">{formatNumber(stats.summary.total_trips)}</div>
                  </div>
                </div>

                <div className="stat-card">
                  <div className="stat-icon">
                    <span className="material-symbols-outlined">stairs</span>
                  </div>
                  <div className="stat-content">
                    <div className="stat-label">Floors Traveled</div>
                    <div className="stat-value">{formatNumber(stats.summary.total_floors_traveled)}</div>
                  </div>
                </div>

                <div className="stat-card">
                  <div className="stat-icon">
                    <span className="material-symbols-outlined">schedule</span>
                  </div>
                  <div className="stat-content">
                    <div className="stat-label">Avg Travel Time</div>
                    <div className="stat-value">{formatDuration(stats.summary.avg_trip_duration)}</div>
                  </div>
                </div>

                <div className="stat-card">
                  <div className="stat-icon">
                    <span className="material-symbols-outlined">speed</span>
                  </div>
                  <div className="stat-content">
                    <div className="stat-label">Avg Speed</div>
                    <div className="stat-value">
                      {stats.summary.avg_speed_floors_per_min.toFixed(1)}
                      <span className="stat-unit">fl/min</span>
                    </div>
                  </div>
                </div>

                {waitTimeStats && waitTimeStats.total_served > 0 && (
                  <div className="stat-card">
                    <div className="stat-icon">
                      <span className="material-symbols-outlined">hourglass_empty</span>
                    </div>
                    <div className="stat-content">
                      <div className="stat-label">Avg Wait Time</div>
                      <div className="stat-value">
                        {waitTimeStats.avg_wait_time}
                        <span className="stat-unit">sec</span>
                      </div>
                    </div>
                  </div>
                )}

                {predictionAccuracy && predictionAccuracy.overall.total_predictions > 0 && (
                  <div className="stat-card">
                    <div className="stat-icon prediction">
                      <span className="material-symbols-outlined">psychology</span>
                    </div>
                    <div className="stat-content">
                      <div className="stat-label">ETA Accuracy</div>
                      <div className="stat-value">
                        {predictionAccuracy.overall.accuracy_pct}
                        <span className="stat-unit">%</span>
                      </div>
                    </div>
                  </div>
                )}
              </div>

              {/* Per-Car Stats */}
              <div className="section">
                <h3 className="section-title">Performance by Elevator</h3>
                <div className="car-stats-grid">
                  {Object.entries(stats.by_car).map(([carId, carStats]) => (
                    <div key={carId} className="car-stat-card">
                      <div className="car-stat-header">
                        <h4>Car {carId}</h4>
                        <span className="status-badge online">Active</span>
                      </div>
                      <div className="car-stat-body">
                        <div className="car-stat-item">
                          <span className="label">Stops</span>
                          <span className="value">{formatNumber(carStats.total_trips || 0)}</span>
                        </div>
                        <div className="car-stat-item">
                          <span className="label">Floors Traveled</span>
                          <span className="value">{formatNumber(carStats.total_floors || 0)}</span>
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            </>
          )}

          {/* History Tab */}
          {activeTab === 'history' && (
            <div className="section">
              <div className="history-filter-bar">
                <div className="history-event-filters">
                  <button
                    className={`filter-btn event-stop ${historyEventFilters.includes('stops') ? 'active' : ''}`}
                    onClick={() => toggleEventFilter('stops')}
                  >
                    <span className="material-symbols-outlined">pin_drop</span>
                    Stops
                  </button>
                  <button
                    className={`filter-btn event-selection ${historyEventFilters.includes('selections') ? 'active' : ''}`}
                    onClick={() => toggleEventFilter('selections')}
                  >
                    <span className="material-symbols-outlined">dialpad</span>
                    Selections
                  </button>
                  <button
                    className={`filter-btn event-hallcall ${historyEventFilters.includes('hallcalls') ? 'active' : ''}`}
                    onClick={() => toggleEventFilter('hallcalls')}
                  >
                    <span className="material-symbols-outlined">call</span>
                    Hall Calls
                  </button>
                  <button
                    className={`filter-btn event-parked ${historyEventFilters.includes('parked') ? 'active' : ''}`}
                    onClick={() => toggleEventFilter('parked')}
                  >
                    <span className="material-symbols-outlined">local_parking</span>
                    Parked
                  </button>
                  <button
                    className={`filter-btn event-service-mode-info ${historyEventFilters.includes('independent') ? 'active' : ''}`}
                    onClick={() => toggleEventFilter('independent')}
                  >
                    <span className="material-symbols-outlined">key</span>
                    Independent
                  </button>
                  <button
                    className={`filter-btn event-service-mode-warn ${historyEventFilters.includes('safe_mode') ? 'active' : ''}`}
                    onClick={() => toggleEventFilter('safe_mode')}
                  >
                    <span className="material-symbols-outlined">gpp_maybe</span>
                    Safe Mode
                  </button>
                  <button
                    className={`filter-btn event-service-mode-diag ${historyEventFilters.includes('maintenance') ? 'active' : ''}`}
                    onClick={() => toggleEventFilter('maintenance')}
                  >
                    <span className="material-symbols-outlined">build</span>
                    Maintenance
                  </button>
                  <button
                    className={`filter-btn event-service-mode-watchdog ${historyEventFilters.includes('watchdog') ? 'active' : ''}`}
                    onClick={() => toggleEventFilter('watchdog')}
                  >
                    <span className="material-symbols-outlined">monitor_heart</span>
                    Watchdog
                  </button>
                </div>
                <div className="history-car-filters">
                  {['1', '2', '3', '4'].map(carId => (
                    <button
                      key={carId}
                      className={`filter-btn car-filter car-${carId} ${historyCarFilters.includes(carId) ? 'active' : ''}`}
                      onClick={() => toggleCarFilter(carId)}
                    >
                      {carId}
                    </button>
                  ))}
                </div>
              </div>

              <div className="history-results-count">
                {filteredEvents.length} events
                {elevatorHistory && filteredEvents.length !== elevatorHistory.events?.length && (
                  <span className="filtered-note"> (filtered from {elevatorHistory.events?.length})</span>
                )}
              </div>

              {filteredEvents.length > 0 ? (
                <div className="data-table-container">
                  <table className="data-table history-table">
                    <thead>
                      <tr>
                        <th>Time</th>
                        <th>Car</th>
                        <th>Event</th>
                        <th>Floor</th>
                        <th>Details</th>
                      </tr>
                    </thead>
                    <tbody>
                      {filteredEvents.slice(0, historyDisplayLimit).map((event, index) => {
                        const time = new Date(event.timestamp);
                        const timeStr = time.toLocaleTimeString('en-US', {
                          hour: 'numeric',
                          minute: '2-digit',
                          second: '2-digit',
                          hour12: true
                        });
                        const dateStr = time.toLocaleDateString('en-US', {
                          month: 'short',
                          day: 'numeric'
                        });

                        const getEventIcon = () => {
                          if (event.event_type === 'service_mode') {
                            if (event.mode === 'safe_mode') return 'gpp_maybe';
                            if (event.mode === 'independent') return 'key';
                            if (event.mode === 'offline') return 'cloud_off';
                            if (event.mode === 'maintenance') return 'build';
                            if (event.mode === 'watchdog') return 'monitor_heart';
                            return 'check_circle';  // cleared/operational/normal/online
                          }
                          if (event.event_type === 'selection') return 'dialpad';
                          if (event.is_parked || event.reason?.includes('Parking')) return 'local_parking';
                          if (event.reason?.includes('Hall call')) return 'call';
                          return 'pin_drop';
                        };

                        const getEventClass = () => {
                          if (event.event_type === 'service_mode') {
                            if (event.mode === 'safe_mode' || event.mode === 'offline') return 'event-service-mode-warn';
                            if (event.mode === 'independent') return 'event-service-mode-info';
                            if (event.mode === 'maintenance') return 'event-service-mode-diag';
                            if (event.mode === 'watchdog') return 'event-service-mode-watchdog';
                            return 'event-service-mode';  // cleared/operational/normal/online
                          }
                          if (event.event_type === 'selection') return 'event-selection';
                          if (event.is_parked || event.reason?.includes('Parking')) return 'event-parked';
                          if (event.reason?.includes('Hall call')) return 'event-hallcall';
                          return 'event-stop';
                        };

                        return (
                          <tr key={index} className={getEventClass()}>
                            <td className="timestamp-cell">
                              <div className="time-primary">{timeStr}</div>
                              <div className="time-secondary">{dateStr}</div>
                            </td>
                            <td className="car-cell">
                              <span className={`car-badge car-${event.car_id}`}>
                                Car {event.car_id}
                              </span>
                            </td>
                            <td className="event-cell">
                              <span className="material-symbols-outlined">{getEventIcon()}</span>
                              <span className="event-type">
                                {event.event_type === 'service_mode' ? 'Service Mode'
                                  : event.event_type === 'selection' ? 'Selection'
                                  : 'Stop'}
                              </span>
                            </td>
                            <td className="floor-cell">F{event.floor}</td>
                            <td className="details-cell">
                              <span className={`reason-badge ${getEventClass()}`}>
                                {event.reason}
                              </span>
                              {event.details && (
                                <span className="event-details">{event.details}</span>
                              )}
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                  {filteredEvents.length > historyDisplayLimit && (
                    <button
                      className="load-more-btn"
                      onClick={() => setHistoryDisplayLimit(prev => prev + 100)}
                    >
                      Load More ({filteredEvents.length - historyDisplayLimit} remaining)
                    </button>
                  )}
                </div>
              ) : (
                <div className="no-data-section">
                  <span className="material-symbols-outlined">history</span>
                  <p>No elevator activity recorded in this period</p>
                </div>
              )}
            </div>
          )}

          {/* Dispatch Predictions Tab */}
          {activeTab === 'predictions' && (
            <>
              {/* Method Sub-Tabs */}
              <div className="method-subtabs">
                <button
                  className={`method-subtab ${methodSubTab === 'overview' ? 'active' : ''}`}
                  onClick={() => setMethodSubTab('overview')}
                >
                  Overview
                </button>
                <button
                  className={`method-subtab ${methodSubTab === 'success' ? 'active' : ''}`}
                  onClick={() => setMethodSubTab('success')}
                >
                  Success Metrics
                </button>
                <button
                  className={`method-subtab ${methodSubTab === 'eta' ? 'active' : ''}`}
                  onClick={() => setMethodSubTab('eta')}
                >
                  Model Fundamentals
                </button>
              </div>

              {/* Overview Sub-Tab */}
              {methodSubTab === 'overview' && (
                <>
                  {loading && !hasLoadedOnce && (
                    <div className="table-loading">
                      <span className="material-symbols-outlined spinning">sync</span>
                      Loading predictions...
                    </div>
                  )}
                  {!loading && methodAccuracy && (methodAccuracy.by_method?.eta_first?.initial?.total > 0) && (
                    <div className="section">
                      <h3 className="section-title">
                        ETA Model Accuracy (2s → Mid → Final)
                        <span className="anomaly-badge prediction-badge">
                          {methodAccuracy.by_method?.eta_first?.initial?.total || 0} predictions
                        </span>
                        <button
                          className="clear-predictions-btn"
                          onClick={clearPredictions}
                          disabled={clearingPredictions}
                          title="Clear all prediction data and restart services"
                        >
                          {clearingPredictions ? (
                            <span className="material-symbols-outlined spinning">sync</span>
                          ) : (
                            <span className="material-symbols-outlined">delete_sweep</span>
                          )}
                          {clearingPredictions ? 'Clearing...' : 'Clear'}
                        </button>
                        {clearResult && (
                          <span className={`clear-result ${clearResult.success ? 'success' : 'error'}`}>
                            {clearResult.message}
                          </span>
                        )}
                      </h3>

                      <div className="method-comparison-grid">
                        {['eta_first'].map(method => {
                          const initial = methodAccuracy.by_method?.[method]?.initial || { total: 0, correct: 0 };
                          const mid = methodAccuracy.by_method?.[method]?.mid || { total: 0, correct: 0 };
                          const final_ = methodAccuracy.by_method?.[method]?.final || { total: 0, correct: 0 };
                          const initialAcc = initial.total > 0 ? ((initial.correct / initial.total) * 100).toFixed(0) : '—';
                          const midAcc = mid.total > 0 ? ((mid.correct / mid.total) * 100).toFixed(0) : '—';
                          const finalAcc = final_.total > 0 ? ((final_.correct / final_.total) * 100).toFixed(0) : '—';
                          const methodName = 'ETA Model';
                          const methodIcon = 'speed';
                          const cardClass = 'eta';

                          return (
                            <div key={method} className={`method-card ${cardClass}`}>
                              <div className="method-icon">
                                <span className="material-symbols-outlined">{methodIcon}</span>
                              </div>
                              <div className="method-name">{methodName}</div>
                              <div className="method-accuracy-triple">
                                <span className="acc-initial" title="2s window">{initialAcc}{initialAcc !== '—' ? '%' : ''}</span>
                                <span className="acc-arrow">→</span>
                                <span className="acc-mid" title="Mid (~6s before arrival)">{midAcc}{midAcc !== '—' ? '%' : ''}</span>
                                <span className="acc-arrow">→</span>
                                <span className="acc-final" title="Final">{finalAcc}{finalAcc !== '—' ? '%' : ''}</span>
                              </div>
                              <div className="method-detail">
                                {initial.total > 0 ? `${initial.correct}/${initial.total} @2s, ${mid.correct}/${mid.total} mid, ${final_.correct}/${final_.total} final` : 'No predictions'}
                              </div>
                            </div>
                          );
                        })}
                      </div>

                      {/* Method Outcomes Comparison Table */}
                      <div className="data-table-container" style={{ marginTop: '1.5rem' }}>
                        <div className="outcomes-header">
                          <h4>Recent Outcomes - All Methods</h4>
                          <div className="outcomes-filters">
                            <div className="outcomes-quality-filters">
                              <button
                                className={`filter-btn quality-filter ${outcomesQualityFilter === 'all' ? 'active' : ''}`}
                                onClick={() => setOutcomesQualityFilter('all')}
                              >
                                All
                              </button>
                              <button
                                className={`filter-btn quality-filter good ${outcomesQualityFilter === 'good' ? 'active' : ''}`}
                                onClick={() => setOutcomesQualityFilter('good')}
                              >
                                Good
                              </button>
                              <button
                                className={`filter-btn quality-filter bad ${outcomesQualityFilter === 'bad' ? 'active' : ''}`}
                                onClick={() => setOutcomesQualityFilter('bad')}
                              >
                                Bad
                              </button>
                            </div>
                            <div className="outcomes-car-filters">
                              {['1', '2', '3', '4'].map(carId => (
                                <button
                                  key={carId}
                                  className={`filter-btn car-filter car-${carId} ${outcomesCarFilter.includes(carId) ? 'active' : ''}`}
                                  onClick={() => toggleOutcomesCarFilter(carId)}
                                >
                                  {carId}
                                </button>
                              ))}
                            </div>
                          </div>
                        </div>
                        {methodOutcomes && methodOutcomes.outcomes.length > 0 && (
                          <>
                          <table className="data-table method-outcomes-table">
                            <thead>
                              <tr>
                                <th>Time</th>
                                <th>Floor</th>
                                <th>Dir</th>
                                <th>ETA (2s→final)</th>
                                <th>Override</th>
                                <th>ETA</th>
                                <th>Actual</th>
                                <th>Alerts</th>
                              </tr>
                            </thead>
                            <tbody>
                              {methodOutcomes.outcomes
                                .filter(o => outcomesCarFilter.includes(String(o.actual_car)))
                                .filter(o => {
                                  if (outcomesQualityFilter === 'all') return true;
                                  const isBad = isBadPrediction(o);
                                  return outcomesQualityFilter === 'bad' ? isBad : !isBad;
                                })
                                .slice(0, outcomesDisplayLimit)
                                .map((outcome, index) => {
                                const time = new Date(outcome.timestamp);
                                const timeStr = time.toLocaleTimeString('en-US', {
                                  hour: 'numeric',
                                  minute: '2-digit',
                                  second: '2-digit',
                                  hour12: true
                                });
                                const renderMethodResult = (method) => {
                                  const initial = outcome[`${method}_initial`];
                                  const initialCorrect = outcome[`${method}_initial_correct`];
                                  const final = outcome[`${method}_final`];
                                  const finalCorrect = outcome[`${method}_final_correct`];
                                  const firstCorrect = outcome[`${method}_first_correct`];

                                  if (initial === null && final === null) return <span className="no-pred">—</span>;

                                  // Format first_correct_window: @0s, @2s, etc.
                                  const fcwStr = (firstCorrect !== null && firstCorrect !== undefined && firstCorrect >= 0)
                                    ? <span className="first-correct-tag">@{firstCorrect}s</span>
                                    : null;

                                  // For ETA column (2s→final): Just show final prediction with first-correct tag
                                  // The @Ns tag tells you when the method first got it right
                                  if (method === 'eta_first') {
                                    const displayCar = final ?? initial;
                                    const displayCorrect = final !== null ? finalCorrect : initialCorrect;
                                    return (
                                      <span className={`method-result ${displayCorrect ? 'correct' : 'incorrect'}`}>
                                        {displayCar} {displayCorrect ? '✓' : '✗'}{fcwStr}
                                      </span>
                                    );
                                  }

                                  // For ML (0s→final): Show initial→final if different
                                  if (initial === final) {
                                    const correct = initialCorrect;
                                    return (
                                      <span className={`method-result ${correct ? 'correct' : 'incorrect'}`}>
                                        {initial} {correct ? '✓' : '✗'}{fcwStr}
                                      </span>
                                    );
                                  }

                                  // Show initial→final with separate marks and first correct window
                                  return (
                                    <span className="method-result-dual">
                                      <span className={initialCorrect ? 'correct' : 'incorrect'}>{initial || '?'}{initialCorrect ? '✓' : '✗'}</span>
                                      <span className="arrow">→</span>
                                      <span className={finalCorrect ? 'correct' : 'incorrect'}>{final || '?'}{finalCorrect ? '✓' : '✗'}</span>
                                      {fcwStr}
                                    </span>
                                  );
                                };
                                const rowKey = `${outcome.timestamp}_${outcome.floor}_${outcome.direction}`;
                                const isExpanded = expandedRowKey === rowKey;
                                return (
                                  <React.Fragment key={rowKey}>
                                    <tr
                                      className={`clickable-row ${isExpanded ? 'expanded' : ''}`}
                                      onMouseDown={handleRowMouseDown}
                                      onClick={(e) => fetchPredictionDetail(outcome, e)}
                                      title="Click for detailed analysis"
                                    >
                                      <td className="timestamp-cell">{timeStr}</td>
                                      <td className="floor-cell">F{outcome.floor}</td>
                                      <td className={`direction-cell ${outcome.direction}`}>
                                        {outcome.direction === 'up' ? '↑' : '↓'}
                                      </td>
                                      <td className="method-cell">{renderMethodResult('eta_first')}</td>
                                      <td className="override-cell">
                                        {outcome.override_triggered ? (
                                          <span className="override-badge">Car {outcome.override_car}</span>
                                        ) : (
                                          <span className="no-override">—</span>
                                        )}
                                      </td>
                                      <td className="eta-cell">
                                        {(outcome.eta_at_2s != null || outcome.initial_eta != null) ? (
                                          <span className="eta-result">
                                            <span className="eta-initial" title="ETA at 2s window">
                                              {(outcome.eta_at_2s ?? outcome.initial_eta)?.toFixed(0)}s
                                              {(() => {
                                                // Negate error so positive = late (actual > predicted)
                                                const err = -1 * ((outcome.eta_at_2s_error ?? outcome.initial_eta_error) || 0);
                                                // Red: >10s error (either direction), Orange: 0-10s late, Green: accurate (±2s), Yellow: early by 3-10s
                                                const absErr = Math.abs(err);
                                                const cls = absErr > 10 ? 'late-bad' : err > 0 ? 'late' : absErr <= 2 ? 'accurate' : 'early';
                                                return (
                                                  <span className={`eta-error ${cls}`}>
                                                    ({err > 0 ? '+' : ''}{err.toFixed(0)}s)
                                                  </span>
                                                );
                                              })()}
                                            </span>
                                            {outcome.mid_eta != null && (
                                              <>
                                                <span className="eta-arrow"> → </span>
                                                <span className="eta-mid">
                                                  {outcome.mid_eta?.toFixed(0)}s
                                                  {(() => {
                                                    const err = -1 * (outcome.mid_eta_error || 0);
                                                    const cls = err > 10 ? 'late-bad' : err > 0 ? 'late' : Math.abs(err) <= 2 ? 'accurate' : 'early';
                                                    return (
                                                      <span className={`eta-error ${cls}`}>
                                                        ({err > 0 ? '+' : ''}{err.toFixed(0)}s)
                                                      </span>
                                                    );
                                                  })()}
                                                </span>
                                              </>
                                            )}
                                            <span className="eta-arrow"> → </span>
                                            <span className="eta-final">
                                              {outcome.final_eta?.toFixed(0)}s
                                              {outcome.final_eta_error_corrected != null && (() => {
                                                const err = -1 * (outcome.final_eta_error_corrected || 0);
                                                const cls = err > 10 ? 'late-bad' : err > 0 ? 'late' : Math.abs(err) <= 2 ? 'accurate' : 'early';
                                                return (
                                                  <span className={`eta-error ${cls}`}>
                                                    ({err > 0 ? '+' : ''}{err.toFixed(0)}s)
                                                  </span>
                                                );
                                              })()}
                                            </span>
                                          </span>
                                        ) : (
                                          <span className="no-eta">—</span>
                                        )}
                                      </td>
                                      <td className="car-cell actual">Car {outcome.actual_car}</td>
                                      <td className="alert-cell">
                                        {outcome.alert_count > 0 ? (
                                          <span className="alert-badge" title={`${outcome.alert_count} alert(s) during tracking`}>
                                            <span className="material-symbols-outlined">warning</span>
                                            {outcome.alert_count}
                                          </span>
                                        ) : (
                                          <span className="no-alerts">—</span>
                                        )}
                                      </td>
                                    </tr>
                                    {isExpanded && (
                                      <tr className="detail-row" onClick={(e) => e.stopPropagation()} onMouseDown={(e) => e.stopPropagation()}>
                                        <td colSpan="9">
                                          {detailLoading ? (
                                            <div className="detail-loading">
                                              <span className="material-symbols-outlined spinning">sync</span>
                                              Loading analysis...
                                            </div>
                                          ) : (
                                            PredictionDetailInline
                                          )}
                                        </td>
                                      </tr>
                                    )}
                                  </React.Fragment>
                                );
                              })}
                            </tbody>
                          </table>
                          {methodOutcomes.outcomes.filter(o => outcomesCarFilter.includes(String(o.actual_car))).length > outcomesDisplayLimit && (
                            <button
                              className="load-more-btn"
                              onClick={() => setOutcomesDisplayLimit(prev => prev + 20)}
                            >
                              Load More ({methodOutcomes.outcomes.filter(o => outcomesCarFilter.includes(String(o.actual_car))).length - outcomesDisplayLimit} remaining)
                            </button>
                          )}
                          </>
                        )}
                      </div>
                    </div>
                  )}
                  {!loading && hasLoadedOnce && (!methodAccuracy || !(methodAccuracy.by_method?.eta_first?.initial?.total > 0)) && (
                    <div className="no-data-section">
                      <span className="material-symbols-outlined">psychology</span>
                      <p>No dispatch predictions recorded in this period</p>
                    </div>
                  )}
                </>
              )}

              {/* Success Metrics Sub-Tab */}
              {methodSubTab === 'success' && (
                <>
                  {successMetrics && successMetrics.summary?.total > 0 ? (
                    <div className="section">
                      <h3 className="section-title">
                        Prediction Success (5s Before Service)
                        <span className="anomaly-badge prediction-badge">
                          {successMetrics.summary.total} predictions
                        </span>
                        <button
                          className="clear-predictions-btn"
                          onClick={clearPredictions}
                          disabled={clearingPredictions}
                          title="Clear all prediction data and restart services"
                        >
                          {clearingPredictions ? (
                            <span className="material-symbols-outlined spinning">sync</span>
                          ) : (
                            <span className="material-symbols-outlined">delete_sweep</span>
                          )}
                          {clearingPredictions ? 'Clearing...' : 'Clear'}
                        </button>
                        {clearResult && (
                          <span className={`clear-result ${clearResult.success ? 'success' : 'error'}`}>
                            {clearResult.message}
                          </span>
                        )}
                      </h3>

                      {/* Summary Cards */}
                      <div className="success-metrics-grid">
                        {/* Main Accuracy Card */}
                        <div className="success-card main">
                          <div className="success-icon">
                            <span className="material-symbols-outlined">verified</span>
                          </div>
                          <div className="success-value">
                            {successMetrics.summary.total > 0
                              ? ((successMetrics.summary.correct_at_5s / successMetrics.summary.total) * 100).toFixed(1)
                              : '—'}%
                          </div>
                          <div className="success-label">Correct @ 5s Before</div>
                          <div className="success-detail">
                            {successMetrics.summary.correct_at_5s} / {successMetrics.summary.total}
                          </div>
                        </div>

                        {/* Normal Calls Card */}
                        <div className="success-card normal">
                          <div className="success-icon">
                            <span className="material-symbols-outlined">schedule</span>
                          </div>
                          <div className="success-value">
                            {successMetrics.summary.normal_calls > 0
                              ? ((successMetrics.summary.normal_correct / successMetrics.summary.normal_calls) * 100).toFixed(1)
                              : '—'}%
                          </div>
                          <div className="success-label">Normal Calls (&gt;5s)</div>
                          <div className="success-detail">
                            {successMetrics.summary.normal_correct} / {successMetrics.summary.normal_calls}
                          </div>
                        </div>

                        {/* Fast Calls Card */}
                        <div className="success-card fast">
                          <div className="success-icon">
                            <span className="material-symbols-outlined">bolt</span>
                          </div>
                          <div className="success-value">
                            {successMetrics.summary.fast_calls > 0
                              ? ((successMetrics.summary.fast_correct / successMetrics.summary.fast_calls) * 100).toFixed(1)
                              : '—'}%
                          </div>
                          <div className="success-label">Fast Calls (≤5s)</div>
                          <div className="success-detail">
                            {successMetrics.summary.fast_correct} / {successMetrics.summary.fast_calls}
                          </div>
                        </div>
                      </div>

                      {/* ETA Accuracy Section */}
                      <div className="eta-accuracy-section">
                        <h4>ETA Accuracy (at 5s before service)</h4>
                        <div className="eta-accuracy-grid">
                          <div className="eta-stat">
                            <div className="eta-stat-value">
                              {successMetrics.eta_accuracy.mean_error !== null
                                ? `${successMetrics.eta_accuracy.mean_error > 0 ? '+' : ''}${successMetrics.eta_accuracy.mean_error}s`
                                : '—'}
                            </div>
                            <div className="eta-stat-label">Mean Error</div>
                          </div>
                          <div className="eta-stat">
                            <div className="eta-stat-value">
                              {successMetrics.eta_accuracy.median_error !== null
                                ? `${successMetrics.eta_accuracy.median_error > 0 ? '+' : ''}${successMetrics.eta_accuracy.median_error}s`
                                : '—'}
                            </div>
                            <div className="eta-stat-label">Median Error</div>
                          </div>
                          <div className="eta-stat">
                            <div className="eta-stat-value good">
                              {successMetrics.summary.total > 0
                                ? ((successMetrics.eta_accuracy.within_5s / successMetrics.summary.total) * 100).toFixed(0)
                                : '—'}%
                            </div>
                            <div className="eta-stat-label">Within ±5s</div>
                          </div>
                          <div className="eta-stat">
                            <div className="eta-stat-value">
                              {successMetrics.summary.total > 0
                                ? ((successMetrics.eta_accuracy.within_10s / successMetrics.summary.total) * 100).toFixed(0)
                                : '—'}%
                            </div>
                            <div className="eta-stat-label">Within ±10s</div>
                          </div>
                        </div>
                        <div className="eta-accuracy-breakdown">
                          <span className="overestimate">
                            ↑ {successMetrics.eta_accuracy.overestimates} overestimates
                          </span>
                          <span className="underestimate">
                            ↓ {successMetrics.eta_accuracy.underestimates} underestimates
                          </span>
                        </div>
                      </div>

                      {/* Per-Bank Breakdown */}
                      {Object.keys(successMetrics.by_bank).length > 0 && (
                        <div className="bank-breakdown-section">
                          <h4>By Bank</h4>
                          <div className="bank-breakdown-grid">
                            {Object.entries(successMetrics.by_bank).map(([bank, stats]) => (
                              <div key={bank} className={`bank-card bank-${bank}`}>
                                <div className="bank-name">Bank {bank}</div>
                                <div className="bank-accuracy">
                                  {stats.total > 0 ? ((stats.correct / stats.total) * 100).toFixed(1) : '—'}%
                                </div>
                                <div className="bank-detail">
                                  {stats.correct}/{stats.total} correct
                                  <span className="bank-call-types">
                                    ({stats.normal} normal, {stats.fast} fast)
                                  </span>
                                </div>
                              </div>
                            ))}
                          </div>
                        </div>
                      )}

                      {/* Recent Outcomes Table */}
                      <div className="data-table-container" style={{ marginTop: '1.5rem' }}>
                        <h4>Recent Outcomes with ETA Accuracy</h4>
                        <table className="data-table success-outcomes-table">
                          <thead>
                            <tr>
                              <th>Time</th>
                              <th>Floor</th>
                              <th>Predicted</th>
                              <th>Actual</th>
                              <th>@5s</th>
                              <th>Wait</th>
                              <th>ETA Error</th>
                            </tr>
                          </thead>
                          <tbody>
                            {successMetrics.outcomes.slice(0, 30).map((outcome, idx) => {
                              const time = new Date(outcome.timestamp);
                              const timeStr = time.toLocaleTimeString('en-US', {
                                hour: 'numeric',
                                minute: '2-digit',
                                second: '2-digit',
                                hour12: true
                              });
                              const rowKey = `${outcome.timestamp}_${outcome.floor}_${outcome.direction}`;
                              const isExpanded = expandedRowKey === rowKey;
                              return (
                                <React.Fragment key={rowKey}>
                                  <tr
                                    className={`clickable-row ${isExpanded ? 'expanded' : ''} ${outcome.correct_at_5s ? '' : 'incorrect-row'}`}
                                    onMouseDown={handleRowMouseDown}
                                    onClick={(e) => fetchPredictionDetail(outcome, e)}
                                    title="Click for detailed analysis"
                                  >
                                    <td className="timestamp-cell">{timeStr}</td>
                                    <td className="floor-cell">
                                      F{outcome.floor}
                                      <span className={`direction-badge ${outcome.direction}`}>
                                        {outcome.direction === 'up' ? '↑' : '↓'}
                                      </span>
                                      {outcome.is_fast && <span className="fast-badge">fast</span>}
                                    </td>
                                    <td className={`car-cell car-${outcome.predicted_car}`}>
                                      C{outcome.predicted_car}
                                    </td>
                                    <td className={`car-cell car-${outcome.actual_car}`}>
                                      C{outcome.actual_car}
                                    </td>
                                    <td className={`result-cell ${outcome.correct_at_5s ? 'correct' : 'incorrect'}`}>
                                      {outcome.correct_at_5s ? '✓' : '✗'}
                                    </td>
                                    <td className="wait-cell">
                                      {outcome.actual_wait !== null ? `${outcome.actual_wait}s` : '—'}
                                    </td>
                                    <td className={`eta-error-cell ${outcome.eta_error_at_5s !== null ? (Math.abs(outcome.eta_error_at_5s) <= 5 ? 'good' : Math.abs(outcome.eta_error_at_5s) <= 10 ? 'ok' : 'bad') : ''}`}>
                                      {outcome.eta_error_at_5s !== null
                                        ? `${outcome.eta_error_at_5s > 0 ? '+' : ''}${outcome.eta_error_at_5s}s`
                                        : '—'}
                                    </td>
                                  </tr>
                                  {isExpanded && (
                                    <tr className="detail-row" onClick={(e) => e.stopPropagation()} onMouseDown={(e) => e.stopPropagation()}>
                                      <td colSpan="7">
                                        {detailLoading ? (
                                          <div className="detail-loading">
                                            <span className="material-symbols-outlined spinning">sync</span>
                                            Loading analysis...
                                          </div>
                                        ) : (
                                          PredictionDetailInline
                                        )}
                                      </td>
                                    </tr>
                                  )}
                                </React.Fragment>
                              );
                            })}
                          </tbody>
                        </table>
                      </div>
                    </div>
                  ) : (
                    <div className="no-data-section">
                      <span className="material-symbols-outlined">analytics</span>
                      <p>No success metrics data available in this period</p>
                    </div>
                  )}
                </>
              )}

              {/* Model Fundamentals Sub-Tab */}
              {methodSubTab === 'eta' && (
                <>
                  {methodAccuracy && methodAccuracy.by_method?.eta_first?.initial?.total > 0 ? (
                    <div className="section">
                      <h3 className="section-title">
                        ETA-First Model
                        <span className="anomaly-badge prediction-badge">
                          Lowest ETA wins
                        </span>
                      </h3>

                      <div className="method-detail-card">
                        <div className="method-stat-row">
                          <div className="method-stat">
                            <div className="method-stat-value">
                              {((methodAccuracy.by_method.eta_first.initial.correct / methodAccuracy.by_method.eta_first.initial.total) * 100).toFixed(1)}%
                            </div>
                            <div className="method-stat-label">Initial (0s)</div>
                          </div>
                          <div className="method-stat">
                            <div className="method-stat-value">
                              {methodAccuracy.by_method.eta_first.final?.total > 0 ? ((methodAccuracy.by_method.eta_first.final.correct / methodAccuracy.by_method.eta_first.final.total) * 100).toFixed(1) : '—'}%
                            </div>
                            <div className="method-stat-label">Final</div>
                          </div>
                          <div className="method-stat">
                            <div className="method-stat-value">{methodAccuracy.by_method.eta_first.initial.total}</div>
                            <div className="method-stat-label">Total</div>
                          </div>
                        </div>
                        <div className="method-description">
                          <p>Pure ETA-based dispatch prediction. Each car's estimated time of arrival is calculated using per-car timing data from InfluxDB. The car with the lowest ETA wins.</p>
                          <p>ETA accounts for: travel time, intermediate stops, door cycles, service direction reversal, and bypass risk.</p>
                        </div>
                      </div>

                      {/* Per-Car Timing Table */}
                      {carTiming && carTiming.cars && (
                        <div className="data-table-container" style={{ marginTop: '1.5rem' }}>
                          <h4>
                            Per-Car Timing Parameters
                            <span className="count-badge">last {carTiming.hours || 24}h from InfluxDB</span>
                          </h4>
                          <table className="data-table car-timing-table">
                            <thead>
                              <tr>
                                <th>Metric</th>
                                {Object.keys(carTiming.cars).map(carId => (
                                  <th key={carId}>Car {carId}</th>
                                ))}
                                <th>Default</th>
                              </tr>
                            </thead>
                            <tbody>
                              {[
                                { key: 'aligning_time', label: 'Floor align', unit: 's' },
                                { key: 'door_locked_time', label: 'Door locked', unit: 's' },
                                { key: 'avg_dwell_time', label: 'Avg dwell', unit: 's' },
                              ].map(metric => {
                                const defaultVal = carTiming.defaults?.[metric.key];
                                const carValues = Object.keys(carTiming.cars).map(carId => carTiming.cars[carId]?.[metric.key]);
                                const avg = carValues.filter(v => v != null).reduce((a, b) => a + b, 0) / carValues.filter(v => v != null).length;
                                return (
                                  <tr key={metric.key}>
                                    <td className="metric-label">{metric.label}</td>
                                    {Object.keys(carTiming.cars).map(carId => {
                                      const val = carTiming.cars[carId]?.[metric.key];
                                      const deviation = val != null && avg > 0 ? Math.abs(val - avg) / avg : 0;
                                      const cellClass = deviation > 0.2 ? 'timing-deviant' : '';
                                      return (
                                        <td key={carId} className={`timing-value ${cellClass}`}>
                                          {val != null ? `${val.toFixed(2)}${metric.unit}` : '—'}
                                        </td>
                                      );
                                    })}
                                    <td className="timing-default">
                                      {defaultVal != null ? `${defaultVal.toFixed(2)}${metric.unit}` : '—'}
                                    </td>
                                  </tr>
                                );
                              })}
                              {/* Linear Travel Model section */}
                              {carTiming.linear_model && (
                                <>
                                  <tr className="section-divider">
                                    <td colSpan={Object.keys(carTiming.cars).length + 2} style={{ paddingTop: '0.75rem', fontWeight: '600', fontSize: '0.8rem', color: '#8b8b8b' }}>
                                      Linear Travel Model
                                    </td>
                                  </tr>
                                  <tr>
                                    <td colSpan={Object.keys(carTiming.cars).length + 2} style={{ fontSize: '0.75rem', color: '#999', paddingBottom: '0.5rem' }}>
                                      travel_time = accel_overhead + linear_speed × floors (fitted from 7d trip data)
                                    </td>
                                  </tr>
                                  <tr>
                                    <td className="metric-label">Accel overhead</td>
                                    {Object.keys(carTiming.cars).map(carId => {
                                      const val = carTiming.linear_model?.per_car?.[carId]?.accel_overhead;
                                      return (
                                        <td key={carId} className="timing-value">
                                          {val != null ? `${val.toFixed(2)}s` : '—'}
                                        </td>
                                      );
                                    })}
                                    <td className="timing-default">
                                      {carTiming.linear_model?.defaults?.accel_overhead?.toFixed(2)}s
                                    </td>
                                  </tr>
                                  <tr>
                                    <td className="metric-label">Linear speed</td>
                                    {Object.keys(carTiming.cars).map(carId => {
                                      const val = carTiming.linear_model?.per_car?.[carId]?.linear_speed;
                                      return (
                                        <td key={carId} className="timing-value">
                                          {val != null ? `${val.toFixed(3)}s/fl` : '—'}
                                        </td>
                                      );
                                    })}
                                    <td className="timing-default">
                                      {carTiming.linear_model?.defaults?.linear_speed?.toFixed(3)}s/fl
                                    </td>
                                  </tr>
                                  {/* Scaled Deceleration Model */}
                                  <tr className="section-divider">
                                    <td colSpan={Object.keys(carTiming.cars).length + 2} style={{ paddingTop: '0.75rem', fontWeight: '600', fontSize: '0.8rem', color: '#8b8b8b' }}>
                                      Scaled Deceleration (by distance)
                                    </td>
                                  </tr>
                                  <tr>
                                    <td colSpan={Object.keys(carTiming.cars).length + 2} style={{ fontSize: '0.75rem', color: '#999', paddingBottom: '0.5rem' }}>
                                      decel = min(5.9, 2.0 + 0.2 × floors) — longer trips reach higher speed, need more braking
                                    </td>
                                  </tr>
                                  {[1, 10, 20, 30, 40].map(floors => {
                                    const decel = Math.min(5.9, 2.0 + 0.2 * floors);
                                    return (
                                      <tr key={`decel-${floors}`}>
                                        <td className="metric-label">@ {floors} floor{floors > 1 ? 's' : ''}</td>
                                        {Object.keys(carTiming.cars).map(carId => (
                                          <td key={carId} className="timing-value">
                                            {decel.toFixed(1)}s
                                          </td>
                                        ))}
                                        <td className="timing-default">{decel.toFixed(1)}s</td>
                                      </tr>
                                    );
                                  })}
                                </>
                              )}
                              {/* Travel Samples section */}
                              {carTiming.travel_samples && carTiming.travel_samples.global && (
                                <>
                                  <tr className="section-divider">
                                    <td colSpan={Object.keys(carTiming.cars).length + 2} style={{ paddingTop: '0.75rem', fontWeight: '600', fontSize: '0.8rem', color: '#8b8b8b' }}>
                                      Avg Travel Time (s/floor by distance)
                                    </td>
                                  </tr>
                                  {[1, 10, 20, 30, 40].map(floors => (
                                    <tr key={`sample-${floors}`}>
                                      <td className="metric-label">@ {floors} floor{floors > 1 ? 's' : ''}</td>
                                      {Object.keys(carTiming.cars).map(carId => {
                                        const val = carTiming.travel_samples?.per_car?.[carId]?.[floors];
                                        return (
                                          <td key={carId} className="timing-value">
                                            {val != null ? `${val.toFixed(2)}s/fl` : '—'}
                                          </td>
                                        );
                                      })}
                                      <td className="timing-default">
                                        {carTiming.travel_samples?.global?.[floors]?.toFixed(2)}s/fl
                                      </td>
                                    </tr>
                                  ))}
                                </>
                              )}
                            </tbody>
                          </table>
                        </div>
                      )}

                    </div>
                  ) : (
                    <div className="no-data-section">
                      <span className="material-symbols-outlined">speed</span>
                      <p>No ETA predictions recorded in this period</p>
                    </div>
                  )}
                </>
              )}
            </>
          )}

          {/* Hall Calls Tab */}
          {activeTab === 'hallcalls' && (
            <>
              {/* Hall Call Popularity */}
              {(hallCallPopularity?.total_up > 0 || hallCallPopularity?.total_down > 0) && (
                <div className="section">
                  <h3 className="section-title">
                    Hall Call Popularity
                    <span className="anomaly-badge">
                      {(hallCallPopularity?.total_up || 0) + (hallCallPopularity?.total_down || 0)} total
                    </span>
                  </h3>
                  <div className="data-table-container">
                    {(() => {
                      // Build combined data by floor
                      const upByFloor = {};
                      const downByFloor = {};
                      (hallCallPopularity?.up || []).forEach(item => {
                        upByFloor[item.floor] = item.count;
                      });
                      (hallCallPopularity?.down || []).forEach(item => {
                        downByFloor[item.floor] = item.count;
                      });

                      // Get all floors
                      const allFloors = new Set([
                        ...Object.keys(upByFloor).map(Number),
                        ...Object.keys(downByFloor).map(Number)
                      ]);

                      const totalUp = hallCallPopularity?.total_up || 0;
                      const totalDown = hallCallPopularity?.total_down || 0;
                      const grandTotal = totalUp + totalDown;

                      // Build rows sorted by total count (show all floors with data)
                      const rows = Array.from(allFloors).map(floor => {
                        const up = upByFloor[floor] || 0;
                        const down = downByFloor[floor] || 0;
                        return { floor, up, down, total: up + down };
                      }).sort((a, b) => b.total - a.total);

                      return rows.length > 0 ? (
                        <table className="data-table">
                          <thead>
                            <tr>
                              <th>Floor</th>
                              <th style={{textAlign: 'right'}}>Count</th>
                              <th style={{textAlign: 'right'}}>%</th>
                              <th style={{textAlign: 'right'}}><span className="direction-up">↑</span> Up</th>
                              <th style={{textAlign: 'right'}}>Up %</th>
                              <th style={{textAlign: 'right'}}><span className="direction-down">↓</span> Down</th>
                              <th style={{textAlign: 'right'}}>Down %</th>
                            </tr>
                          </thead>
                          <tbody>
                            {rows.map((row, index) => (
                              <tr key={index}>
                                <td className="floor-cell">Floor {row.floor}</td>
                                <td className="count-cell">{row.total}</td>
                                <td className="percent-cell">{grandTotal ? ((row.total / grandTotal) * 100).toFixed(1) : 0}%</td>
                                <td className="count-cell">{row.up || '-'}</td>
                                <td className="percent-cell">{row.up && totalUp ? ((row.up / totalUp) * 100).toFixed(1) + '%' : '-'}</td>
                                <td className="count-cell">{row.down || '-'}</td>
                                <td className="percent-cell">{row.down && totalDown ? ((row.down / totalDown) * 100).toFixed(1) + '%' : '-'}</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      ) : (
                        <p className="no-data">No calls in this period</p>
                      );
                    })()}
                  </div>
                </div>
              )}

              {/* Hall Call Wait Time by Bank */}
              {waitTimeStats && waitTimeStats.by_bank && Object.keys(waitTimeStats.by_bank).length > 0 && (
                <div className="section">
                  <h3 className="section-title">
                    Hall Call Wait Time by Bank
                    <span className="anomaly-badge">
                      {waitTimeStats.total_served} served
                    </span>
                  </h3>

                  {/* Bank summaries side by side */}
                  <div className="bank-wait-time-grid">
                    {Object.entries(waitTimeStats.by_bank).map(([bankId, bankStats]) => (
                      <div key={bankId} className="bank-wait-time-section">
                        <h4 className="bank-header">
                          {`Bank ${bankId}`}
                          <span className="bank-served-count">{bankStats.total_served} served</span>
                        </h4>
                        <div className="wait-time-summary">
                          <div className="wait-time-card">
                            <div className="wait-time-value">{bankStats.avg_wait_time}s</div>
                            <div className="wait-time-label">Avg Wait</div>
                          </div>
                          {bankStats.by_direction?.up !== undefined && (
                            <div className="wait-time-card up">
                              <div className="wait-time-value">{bankStats.by_direction.up}s</div>
                              <div className="wait-time-label">↑ UP</div>
                            </div>
                          )}
                          {bankStats.by_direction?.down !== undefined && (
                            <div className="wait-time-card down">
                              <div className="wait-time-value">{bankStats.by_direction.down}s</div>
                              <div className="wait-time-label">↓ DOWN</div>
                            </div>
                          )}
                        </div>

                        {/* Hourly table for this bank */}
                        {waitTimeByHour?.by_bank?.[bankId] && period !== '1h' && (
                          <div className="data-table-container" style={{ marginTop: '1rem' }}>
                            <table className="data-table">
                              <thead>
                                <tr>
                                  <th>Hour</th>
                                  <th style={{textAlign: 'right'}}>Served</th>
                                  <th style={{textAlign: 'right'}}>Avg Wait</th>
                                  <th></th>
                                </tr>
                              </thead>
                              <tbody>
                                {(() => {
                                  const hourlyData = waitTimeByHour.by_bank[bankId].filter(h => h.count > 0);
                                  const maxWait = Math.max(...hourlyData.map(h => h.avg_wait_time));
                                  return hourlyData.map((item, index) => {
                                    const barWidth = maxWait > 0 ? (item.avg_wait_time / maxWait) * 100 : 0;
                                    return (
                                      <tr key={index}>
                                        <td className="floor-cell">{item.hour_label}</td>
                                        <td className="count-cell">{item.count}</td>
                                        <td className="count-cell">{item.avg_wait_time}s</td>
                                        <td className="chart-cell">
                                          <div className="inline-bar-container">
                                            <div
                                              className="inline-bar"
                                              style={{width: `${barWidth}%`}}
                                            ></div>
                                          </div>
                                        </td>
                                      </tr>
                                    );
                                  });
                                })()}
                              </tbody>
                            </table>
                          </div>
                        )}
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </>
          )}

          {/* In-Cabin Selects Tab */}
          {activeTab === 'selects' && (
            <>
              {floorSelections && floorSelections.total > 0 && (
                <div className="section">
                  <h3 className="section-title">
                    In-Cabin Floor Selections
                    <span className="anomaly-badge">
                      {floorSelections.total} selections
                    </span>
                  </h3>
                  <div className="data-table-container" style={{ maxWidth: '400px' }}>
                    <h4>Most Selected Floors</h4>
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>Floor</th>
                          <th>Count</th>
                          <th>%</th>
                        </tr>
                      </thead>
                      <tbody>
                        {floorSelections.floors.map((item, index) => (
                          <tr key={index}>
                            <td className="floor-cell">Floor {item.floor}</td>
                            <td className="count-cell">{item.count}</td>
                            <td className="percent-cell">
                              {((item.count / floorSelections.total) * 100).toFixed(1)}%
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}

              {(!floorSelections || floorSelections.total === 0) && (
                <div className="no-data-section">
                  <span className="material-symbols-outlined">dialpad</span>
                  <p>No in-cabin floor selections recorded in this period</p>
                </div>
              )}
            </>
          )}

          {/* Stops Tab */}
          {activeTab === 'stops' && (
            <>
              {/* Floor Analytics - Side by Side */}
              {(floorPopularity.length > 0 || floorPairs.length > 0) && (
                <div className="floor-analytics-grid">
                  {/* Floor Popularity */}
                  {floorPopularity.length > 0 && (
                    <div className="section">
                      <h3 className="section-title">Stops per Floor</h3>
                      <div className="data-table-container">
                        <table className="data-table">
                          <thead>
                            <tr>
                              <th>Rank</th>
                              <th>Floor</th>
                              <th>Stops</th>
                            </tr>
                          </thead>
                          <tbody>
                            {floorPopularity.map((item, index) => (
                              <tr key={index}>
                                <td className="rank-cell">{index + 1}</td>
                                <td className="floor-cell">Floor {item.floor}</td>
                                <td className="count-cell">{formatNumber(item.visits)}</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    </div>
                  )}

                  {/* Floor Pairs */}
                  {floorPairs.length > 0 && (
                    <div className="section">
                      <h3 className="section-title">Most Common Floor Pairs</h3>
                      <div className="data-table-container">
                        <table className="data-table">
                          <thead>
                            <tr>
                              <th>Rank</th>
                              <th>From Floor</th>
                              <th>To Floor</th>
                              <th>Count</th>
                            </tr>
                          </thead>
                          <tbody>
                            {floorPairs.map((item, index) => (
                              <tr key={index}>
                                <td className="rank-cell">{index + 1}</td>
                                <td className="floor-cell">Floor {item.from_floor}</td>
                                <td className="floor-cell">Floor {item.to_floor}</td>
                                <td className="count-cell">{formatNumber(item.count)}</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    </div>
                  )}
                </div>
              )}

              {/* Stops by Hour - only show for periods longer than 1 hour */}
              {hourlyStops.length > 0 && period !== '1h' && (
                <div className="section">
                  <h3 className="section-title">Stops by Hour of Day (Local Time)</h3>
                  <div className="data-table-container">
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>Hour</th>
                          <th>Total Stops</th>
                          <th>Activity</th>
                        </tr>
                      </thead>
                      <tbody>
                        {(() => {
                          const maxStops = Math.max(...hourlyStops.map(h => h.stops));
                          return hourlyStops.map((item, index) => {
                            const barWidth = maxStops > 0 ? (item.stops / maxStops) * 100 : 0;
                            return (
                              <tr key={index}>
                                <td className="floor-cell">{item.hour_label}</td>
                                <td className="count-cell">{formatNumber(item.stops)}</td>
                                <td className="chart-cell">
                                  <div className="inline-bar-container">
                                    <div
                                      className="inline-bar"
                                      style={{width: `${barWidth}%`}}
                                    ></div>
                                  </div>
                                </td>
                              </tr>
                            );
                          });
                        })()}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}
            </>
          )}

          {/* Anomalies Tab */}
          {activeTab === 'anomalies' && (
            <>
              {/* Door Retry Sequences Section */}
              {doorRetrySequences && doorRetrySequences.summary.total_events > 0 && (
                <div className="section">
                  <h3 className="section-title">
                    Door Retry Sequences
                    <span className="anomaly-badge">
                      {doorRetrySequences.summary.total_events} events
                    </span>
                  </h3>

                  {/* Summary Cards */}
                  <div className="anomaly-summary">
                    <div className="anomaly-summary-card">
                      <span className="material-symbols-outlined severity-medium">door_front</span>
                      <div className="anomaly-summary-content">
                        <div className="anomaly-summary-label">Total Retries</div>
                        <div className="anomaly-summary-value">{doorRetrySequences.summary.total_events}</div>
                      </div>
                    </div>
                    <div className="anomaly-summary-card">
                      <span className="material-symbols-outlined" style={{color: '#4caf50'}}>check_circle</span>
                      <div className="anomaly-summary-content">
                        <div className="anomaly-summary-label">Completed</div>
                        <div className="anomaly-summary-value">{doorRetrySequences.summary.completed}</div>
                      </div>
                    </div>
                    <div className="anomaly-summary-card">
                      <span className="material-symbols-outlined severity-high">cancel</span>
                      <div className="anomaly-summary-content">
                        <div className="anomaly-summary-label">Abandoned</div>
                        <div className="anomaly-summary-value">{doorRetrySequences.summary.abandoned}</div>
                      </div>
                    </div>
                    <div className="anomaly-summary-card">
                      <span className="material-symbols-outlined">layers</span>
                      <div className="anomaly-summary-content">
                        <div className="anomaly-summary-label">Affected Floors</div>
                        <div className="anomaly-summary-value">{doorRetrySequences.summary.affected_floors}</div>
                      </div>
                    </div>
                  </div>

                  {/* Problematic Floors */}
                  {doorRetrySequences.problematic_floors && doorRetrySequences.problematic_floors.length > 0 && (
                    <div className="subsection">
                      <h4>Most Affected Floors</h4>
                      <div className="floor-chips">
                        {doorRetrySequences.problematic_floors.map(([floor, count], index) => (
                          <span key={floor} className={`floor-chip ${index < 3 ? 'hot' : ''}`}>
                            F{floor}: {count}
                          </span>
                        ))}
                      </div>
                    </div>
                  )}

                  {/* Recent Events Table */}
                  <div className="data-table-container">
                    <table className="data-table anomaly-table">
                      <thead>
                        <tr>
                          <th>Time</th>
                          <th>Car</th>
                          <th>Floor</th>
                          <th>Retries</th>
                          <th>Duration</th>
                          <th>Outcome</th>
                        </tr>
                      </thead>
                      <tbody>
                        {doorRetrySequences.events.slice(0, 20).map((event, index) => (
                          <tr key={index} className={`anomaly-row ${event.outcome === 'abandoned' ? 'high' : 'medium'}`}>
                            <td className="time-cell">
                              {new Date(event.timestamp).toLocaleTimeString()}
                            </td>
                            <td className="car-cell">Car {event.car_id}</td>
                            <td className="floor-cell">Floor {event.floor}</td>
                            <td className="retry-cell">{event.retry_count}</td>
                            <td className="duration-cell">{event.total_duration}s</td>
                            <td className="outcome-cell">
                              <span className={`outcome-badge ${event.outcome}`}>
                                {event.outcome === 'completed' ? '✓' : '✗'} {event.outcome}
                              </span>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>

                  <div className="anomaly-info">
                    <span className="material-symbols-outlined">info</span>
                    <p>
                      Door retry sequences occur when the elevator door tries to open multiple times before succeeding.
                      "Abandoned" means the car moved away without the door opening. Frequent retries at specific floors may indicate obstructions or sensor issues.
                    </p>
                  </div>
                </div>
              )}

              {/* Behavioral Anomalies Section */}
              {anomalies && anomalies.summary.total_anomalies > 0 ? (
                <div className="section">
                  <h3 className="section-title">
                    Behavioral Anomalies
                    <span className="anomaly-badge">
                      {anomalies.summary.total_anomalies} detected
                    </span>
                  </h3>

                  {/* Summary Cards */}
                  <div className="anomaly-summary">
                    <div className="anomaly-summary-card">
                      <span className="material-symbols-outlined severity-high">warning</span>
                      <div className="anomaly-summary-content">
                        <div className="anomaly-summary-label">High Severity</div>
                        <div className="anomaly-summary-value">{anomalies.summary.high_severity}</div>
                      </div>
                    </div>
                    <div className="anomaly-summary-card">
                      <span className="material-symbols-outlined severity-medium">error</span>
                      <div className="anomaly-summary-content">
                        <div className="anomaly-summary-label">Medium Severity</div>
                        <div className="anomaly-summary-value">{anomalies.summary.medium_severity}</div>
                      </div>
                    </div>
                    <div className="anomaly-summary-card">
                      <span className="material-symbols-outlined">elevator</span>
                      <div className="anomaly-summary-content">
                        <div className="anomaly-summary-label">Affected Cars</div>
                        <div className="anomaly-summary-value">{anomalies.summary.affected_cars}</div>
                      </div>
                    </div>
                    <div className="anomaly-summary-card">
                      <span className="material-symbols-outlined">layers</span>
                      <div className="anomaly-summary-content">
                        <div className="anomaly-summary-label">Affected Floors</div>
                        <div className="anomaly-summary-value">{anomalies.summary.affected_floors}</div>
                      </div>
                    </div>
                  </div>

                  {/* Anomaly Details Table */}
                  <div className="data-table-container">
                    <table className="data-table anomaly-table">
                      <thead>
                        <tr>
                          <th>Severity</th>
                          <th>Car</th>
                          <th>Floor</th>
                          <th>State</th>
                          <th>Duration</th>
                          <th>Expected</th>
                          <th>Deviation</th>
                        </tr>
                      </thead>
                      <tbody>
                        {anomalies.anomalies.map((anomaly, index) => (
                          <tr key={index} className={`anomaly-row ${anomaly.severity}`}>
                            <td className="severity-cell">
                              <span className={`severity-badge ${anomaly.severity}`}>
                                {anomaly.severity === 'high' ? '⚠️' : '⚡'}
                              </span>
                            </td>
                            <td className="car-cell">Car {anomaly.car_id}</td>
                            <td className="floor-cell">Floor {anomaly.floor}</td>
                            <td className="state-cell">{formatStateName(anomaly.state)}</td>
                            <td className="duration-cell">{anomaly.avg_duration.toFixed(2)}s</td>
                            <td className="baseline-cell">{anomaly.baseline_avg.toFixed(2)}s</td>
                            <td className="deviation-cell">
                              <span className={`deviation-indicator ${anomaly.anomaly_type}`}>
                                {anomaly.anomaly_type === 'slower' ? '↑' : '↓'} {anomaly.deviation_ratio}x
                              </span>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>

                  {/* Helpful explanation */}
                  <div className="anomaly-info">
                    <span className="material-symbols-outlined">info</span>
                    <p>
                      Anomalies indicate elevators or floors with significantly different behavior patterns.
                      High deviations may suggest maintenance needs, mechanical issues, or unusual usage patterns.
                    </p>
                  </div>
                </div>
              ) : (
                <div className="no-data-section">
                  <span className="material-symbols-outlined">check_circle</span>
                  <p>No behavioral anomalies detected in this period</p>
                </div>
              )}
            </>
          )}
        </div>
      )}

    </div>
  );
}

export default Analytics;
