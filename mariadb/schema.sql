-- erix_db — MariaDB schema
-- Central time-series database for the home energy system.
-- All tables use ENGINE=InnoDB, charset utf8mb4.

-- ---------------------------------------------------------------------------
-- energy
-- ---------------------------------------------------------------------------
-- One row every 5 minutes. Each service writes its own columns; the
-- 5-minute timestamp (ts) links them together.
-- Written by: read_p1 (p1_*, sph_*, used_energy_*), read_seplos (seplos_*),
--             read_resol (resol_*), read_otthing (honeywell_ot_*),
--             transfer_p60 (sparrow_*)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `energy` (
  `id`                                  bigint(20)   NOT NULL AUTO_INCREMENT,
  `ts`                                  datetime     NOT NULL,
  `cost_elec_var_eur`                   double       DEFAULT NULL COMMENT 'Variabele stroomkost interval (EUR)',
  `cost_gas_var_eur`                    double       DEFAULT NULL COMMENT 'Variabele gaskost interval (EUR)',
  -- BMW (read_bmw, since 2026-07-19). The SoC is the REST poll value, not the streaming one:
  -- vehicle.powertrain.electric.battery.stateOfCharge.displayed carries a decimal but only
  -- arrives in the burst the car sends on parking or waking (4 samples in 6 days), where the
  -- REST poll delivers every 30 min. bmw_ev_start_dt is the *resolved* cheapest charge start,
  -- computed in read_bmw so the dashboard reads an answer instead of re-deriving the search.
  `bmw_soc_pct`                         decimal(5,2) DEFAULT NULL COMMENT 'BMW battery SoC % (REST poll)',
  `bmw_range_km`                        smallint(6)  DEFAULT NULL COMMENT 'BMW remaining electric range km',
  `bmw_connector_status`                varchar(24)  DEFAULT NULL COMMENT 'BMW charge connector CONNECTED/DISCONNECTED',
  `bmw_ev_start_dt`                     datetime     DEFAULT NULL COMMENT 'Planned cheapest EV charge start',
  `p1_electricity_today_kwh`            double       DEFAULT NULL,
  `p1_energy_export_high_kwh`           double       DEFAULT NULL COMMENT 'Cumulative export tariff 2 (high) kWh',
  `p1_energy_export_low_kwh`            double       DEFAULT NULL COMMENT 'Cumulative export tariff 1 (low) kWh',
  `p1_energy_import_high_kwh`           double       DEFAULT NULL COMMENT 'Cumulative import tariff 2 (high) kWh',
  `p1_energy_import_low_kwh`            double       DEFAULT NULL COMMENT 'Cumulative import tariff 1 (low) kWh',
  `p1_energy_today_export_kwh`          double       DEFAULT NULL COMMENT 'Net export today kWh',
  `p1_energy_today_import_kwh`          double       DEFAULT NULL COMMENT 'Net import today kWh',
  `p1_energy_today_kwh`                 double       DEFAULT NULL COMMENT 'Net energy today kWh (import - export)',
  `p1_gas_today_m3`                     double       DEFAULT NULL COMMENT 'Gas consumed today m3',
  `p1_gas_total_m3`                     double       DEFAULT NULL COMMENT 'Cumulative gas counter m3',
  `p1_power_export_w`                   double       DEFAULT NULL COMMENT 'Smoothed export power W',
  `p1_power_import_w`                   double       DEFAULT NULL COMMENT 'Smoothed import power W',
  -- Resol Fehlermaske: a 31-bit bitmask (packet 0x7E11, payload offset 96..99), so it needs
  -- an int, not a smallint. It was smallint until 2026-07-17 and held 0 in all 45796 rows --
  -- partly because read_resol dropped any row with a non-zero mask, and partly because a real
  -- mask could not physically fit. RESOL does not publish the bit layout.
  `resol_error_code`                    int(10) unsigned DEFAULT NULL COMMENT 'Resol Fehlermaske (31-bit bitmask, packet 0x7E11 offset 96)',
  `resol_relay_1`                       tinyint(4)   DEFAULT NULL COMMENT '% solar collector pump',
  -- The solar pump CYCLES on weak sun (starts at its 30 % minimum, cools the collector below the
  -- switch-off delta-T within minutes, stops, restarts): resol_relay_1 is one snapshot at the tick
  -- and caught a fraction of that (2026-10-29: 0 at 14:50..15:15 while the pump ran). read_resol
  -- therefore stays on the VBus stream for the rest of the interval and time-weights every
  -- broadcast (~1/s); only the aggregate lands here. Scaled from the time actually observed to
  -- the 300 s bucket; NULL when under 60 s was observed. Added 2026-10-29.
  `resol_r1_on_s`                       smallint(6)  DEFAULT NULL COMMENT 'solar pump (R1) seconds on in this 5-min bucket, from the VBus stream',
  `resol_r1_avg_pct`                    float        DEFAULT NULL COMMENT 'solar pump (R1) time-weighted average % over this bucket',
  `resol_relay_2`                       tinyint(4)   DEFAULT NULL COMMENT '% 3-way valve glycol',
  `resol_relay_3`                       tinyint(4)   DEFAULT NULL COMMENT '% wood gasifier pump',
  `resol_relay_6`                       tinyint(4)   DEFAULT NULL COMMENT 'OLD/DEFUNCT R6 channel for the return 3-way valve: valve shorted ~2026-10, likely killed the R6 thyristor on the Resol M1, and the valve was rewired off Resol onto a Zigbee plug 2026-10-15. Resol may still log its intent here but it no longer drives the valve -- ignore for valve state; use buffer_valve_* instead',
  -- The buffer valves, by FUNCTION, not by Resol channel or device name. Both have been driven since
  -- 2026-12-27 by one Zigbee 4-relay module (zigbee2mqtt "4_realais_switch_for_heating_water_valves"),
  -- Resol out of the loop. ON = open. Both OFF: through the radiators only, the tank bypassed. Thermal
  -- valve ON only: through the radiators, then the radiator return through the tank. Both ON: as that,
  -- plus straight from the hot supply line through the tank. Motorised ON with thermal OFF: no flow
  -- through the tank, only a short-circuit of the radiators -- not used. "R9" is the thermal valve's name on the
  -- drawing, left from when Resol relay R9 drove it. wp_control is the sole writer: it caches
  -- the module's own reports (every ~3 min) and upserts both here, so the real buffer routing lands in
  -- the same 5-minute row as the resol_* hydraulics data. NULL = no fresh report (module silent).
  -- From 2026-10-15 to 2026-12-27 the thermal valve sat on its own Third Reality plug
  -- ("230V smart switch 5 3-way retour-buffer-valve"), which also metered power: buffer_valve_power_w
  -- holds that history (Watts 22CX coil ~1.8 W energised, ~0 W not) and is no longer written.
  `buffer_valve_state`                  tinyint(4)   DEFAULT NULL COMMENT 'Thermal valve "R9": 1=ON (open: the radiator return goes through the tank), 0=OFF (closed: tank bypassed); relay l2 of the valve module (plug 5 before 2026-12-27)',
  `buffer_valve_power_w`                float        DEFAULT NULL COMMENT 'HISTORY ONLY (2026-10-15..12-27): old plug power W (~1.8=energized, ~0=not); not written since the relay module (no metering)',
  `buffer_charge_valve_state`           tinyint(4)   DEFAULT NULL COMMENT 'Motorised valve: 1=ON (open: with the thermal valve also ON, hot supply water also goes straight through the tank), 0=OFF (closed); relay l1 of the valve module, since 2026-12-27',
  -- What wp_control's buffer control (buffer_control.py) WOULD do, logged in shadow mode before it is ever
  -- allowed to switch the valves above (2026-12-27). Comparing it with the tank temperatures and prices
  -- afterwards shows whether the rules make sense. NULL = WP_BUFFER off or the cycle failed.
  `buffer_shadow_mode`                  tinyint(4)   DEFAULT NULL COMMENT 'Buffer control mode (shadow or live, WP_BUFFER): 0=normal (tank bypassed), 1=discharge (thermal valve only), 2=charge (both valves), 3=pre-discharge before a cheap block (thermal valve only, lowered flow)',
  `buffer_shadow_flow_c`                float        DEFAULT NULL COMMENT 'Flow target °C while charging (raised) or discharging/pre-discharging (lowered): commanded when live, would-be in shadow (NULL otherwise)',
  `wp_pump_power_w`                     float        DEFAULT NULL COMMENT 'Power of the plug feeding the P60 control unit (W): ~48 = circulation pump running, ~2 = stopped (wp_control, since 2026-12-28)',
  `resol_temp_1_c`                      float        DEFAULT NULL COMMENT 'T1 solar collector °C',
  `resol_temp_2_c`                      float        DEFAULT NULL COMMENT 'T2 tank upper-middle °C',
  `resol_temp_3_c`                      float        DEFAULT NULL COMMENT 'T3 tank lower-middle °C',
  `resol_temp_4_c`                      float        DEFAULT NULL COMMENT 'T4 tank bottom °C',
  `resol_temp_5_c`                      float        DEFAULT NULL COMMENT 'T5 wood gasifier °C',
  `resol_temp_6_c`                      float        DEFAULT NULL COMMENT 'T6 tank top °C',
  `resol_temp_7_c`                      float        DEFAULT NULL COMMENT 'T7 CH return water °C',
  `resol_temp_8_c`                      float        DEFAULT NULL COMMENT 'T8 chimney °C',
  `resol_temp_9_c`                      float        DEFAULT NULL COMMENT 'T9 wood gasifier water inlet °C',
  `resol_temp_10_c`                     float        DEFAULT NULL COMMENT 'T10 cold water inlet °C',
  `resol_temp_11_c`                     float        DEFAULT NULL COMMENT 'T11 hot water outlet °C',
  `resol_temp_12_c`                     float        DEFAULT NULL COMMENT 'T12 CH outlet °C',
  `resol_temp_17_c`                     float        DEFAULT NULL COMMENT 'T17 collector inlet °C',
  `resol_temp_18_c`                     float        DEFAULT NULL COMMENT 'T18 tank-to-gasifier °C',
  `resol_temp_19_c`                     float        DEFAULT NULL COMMENT 'T19 CH tank inlet °C',
  `resol_volume_13_lpm`                 float        DEFAULT NULL COMMENT 'vol13 DHW tank flow l/min',
  `resol_volume_17_lpm`                 float        DEFAULT NULL COMMENT 'vol17 collector flow l/min',
  `resol_volume_18_lpm`                 float        DEFAULT NULL COMMENT 'vol18 gasifier flow l/min',
  `resol_volume_19_lpm`                 float        DEFAULT NULL COMMENT 'vol19 CH flow l/min',
  `resol_wmz1_today_kwh`                double       DEFAULT NULL,
  `resol_wmz1_total_kwh`                double       DEFAULT NULL,
  `resol_wmz2_today_kwh`                double       DEFAULT NULL,
  `resol_wmz2_total_kwh`                double       DEFAULT NULL,
  `resol_wmz3_today_kwh`                double       DEFAULT NULL,
  `resol_wmz3_total_kwh`                double       DEFAULT NULL,
  `resol_wmz4_today_kwh`                double       DEFAULT NULL,
  `resol_wmz4_total_kwh`                double       DEFAULT NULL,
  `seplos_alarm_active`                 int(11)      DEFAULT NULL,
  `seplos_cel1_voltage_v`               float        DEFAULT NULL COMMENT 'Cell 1 voltage (V)',
  `seplos_cel2_voltage_v`               float        DEFAULT NULL COMMENT 'Cell 2 voltage (V)',
  `seplos_cel3_voltage_v`               float        DEFAULT NULL COMMENT 'Cell 3 voltage (V)',
  `seplos_cel4_voltage_v`               float        DEFAULT NULL COMMENT 'Cell 4 voltage (V)',
  `seplos_cel5_voltage_v`               float        DEFAULT NULL COMMENT 'Cell 5 voltage (V)',
  `seplos_cel6_voltage_v`               float        DEFAULT NULL COMMENT 'Cell 6 voltage (V)',
  `seplos_cel7_voltage_v`               float        DEFAULT NULL COMMENT 'Cell 7 voltage (V)',
  `seplos_cel8_voltage_v`               float        DEFAULT NULL COMMENT 'Cell 8 voltage (V)',
  `seplos_cel9_voltage_v`               float        DEFAULT NULL COMMENT 'Cell 9 voltage (V)',
  `seplos_cel10_voltage_v`              float        DEFAULT NULL COMMENT 'Cell 10 voltage (V)',
  `seplos_cel11_voltage_v`              float        DEFAULT NULL COMMENT 'Cell 11 voltage (V)',
  `seplos_cel12_voltage_v`              float        DEFAULT NULL COMMENT 'Cell 12 voltage (V)',
  `seplos_cel13_voltage_v`              float        DEFAULT NULL COMMENT 'Cell 13 voltage (V)',
  `seplos_cel14_voltage_v`              float        DEFAULT NULL COMMENT 'Cell 14 voltage (V)',
  `seplos_cel15_voltage_v`              float        DEFAULT NULL COMMENT 'Cell 15 voltage (V)',
  `seplos_cel16_voltage_v`              float        DEFAULT NULL COMMENT 'Cell 16 voltage (V)',
  `seplos_cell_voltage_delta_mv`        float        DEFAULT NULL COMMENT 'Max cell voltage spread mV',
  `seplos_cell_voltage_max_v`           float        DEFAULT NULL COMMENT 'Highest cell voltage V',
  `seplos_cell_voltage_min_v`           float        DEFAULT NULL COMMENT 'Lowest cell voltage V',
  `seplos_current_a`                    float        DEFAULT NULL COMMENT 'Pack current A (+charge, -discharge)',
  `seplos_direction`                    enum('charge','discharge','idle') DEFAULT NULL,
  `seplos_energy_charged_kwh`           double       DEFAULT NULL COMMENT 'Energy charged today kWh',
  `seplos_energy_discharged_kwh`        double       DEFAULT NULL COMMENT 'Energy discharged today kWh',
  `seplos_error_tb02_voltage`           tinyint(3) unsigned DEFAULT NULL,
  `seplos_error_tb03_temp`              tinyint(3) unsigned DEFAULT NULL,
  `seplos_error_tb05_current`           tinyint(3) unsigned DEFAULT NULL,
  `seplos_error_tb07_FET_state`         tinyint(4) unsigned DEFAULT NULL,
  `seplos_error_tb15_hardfault`         tinyint(3) unsigned DEFAULT NULL,
  `seplos_mode`                         int(11)      DEFAULT NULL,
  `seplos_power_w`                      double       DEFAULT NULL COMMENT 'Pack power W',
  `seplos_soc_pct`                      float        DEFAULT 0   COMMENT 'State of charge %',
  `seplos_temp_cell_max_c`              float        DEFAULT NULL COMMENT 'Hottest cell °C',
  `seplos_temp_cell_min_c`              float        DEFAULT NULL COMMENT 'Coldest cell °C',
  `seplos_temp_env_c`                   float        DEFAULT NULL COMMENT 'Ambient temperature °C',
  `seplos_temp_pow_c`                   float        DEFAULT NULL COMMENT 'Power board temperature °C',
  `seplos_voltage_v`                    float        DEFAULT NULL COMMENT 'Pack voltage V',
  `seplos_warning_active`               int(11)      DEFAULT NULL,
  `sparrow_compressor_speed_rpm`        smallint(6)  DEFAULT NULL,
  `sparrow_compressor_usage`            tinyint(4)   DEFAULT NULL,
  `sparrow_cop`                         float        DEFAULT NULL COMMENT 'Coefficient of Performance',
  `sparrow_electricity_kwh`             double       DEFAULT NULL COMMENT 'Electrical energy consumed kWh',
  `sparrow_gas_boiler_allowed`          enum('off','on') DEFAULT NULL,
  `sparrow_inlet_temp_c`                float        DEFAULT NULL COMMENT 'Refrigerant inlet °C',
  `sparrow_input_power_w`               double       DEFAULT NULL COMMENT 'Electrical power W',
  `sparrow_output_power_w`              double       DEFAULT NULL COMMENT 'Thermal output W',
  `sparrow_outside_temp_c`              float        DEFAULT NULL COMMENT 'Outside air temperature °C',
  `sparrow_room_setpoint_c`             float        DEFAULT NULL COMMENT 'Room temperature setpoint °C',
  `sparrow_room_temp_c`                 float        DEFAULT NULL COMMENT 'Room temperature °C',
  `sparrow_status`                      enum('standby','off','idle','heating','error','defrosting') DEFAULT NULL,
  `sparrow_water_inlet_temp_c`          float        DEFAULT NULL COMMENT 'Water circuit inlet °C',
  `sparrow_water_outlet_temp_c`         float        DEFAULT NULL COMMENT 'Water circuit outlet °C',
  `sparrow_water_pump_active`           enum('off','on') DEFAULT NULL,
  `sparrow_water_target_temp_c`         float        DEFAULT NULL COMMENT 'Target water temperature °C',
  `sph_alarm_code`                      smallint(5) unsigned DEFAULT NULL COMMENT 'Growatt reg 31007 (0=no alarm)',
  `sph_alarm_sub_code`                  smallint(5) unsigned DEFAULT NULL COMMENT 'Growatt reg 31008',
  `sph_bat_act_charge_discharge_power_w` double      DEFAULT NULL COMMENT 'Battery charge/discharge power W (+charge, -discharge)',
  `sph_bat_charge_today_kwh`            double       DEFAULT NULL COMMENT 'Battery charged today kWh',
  `sph_bat_charge_total_kwh`            double       DEFAULT NULL COMMENT 'Battery total charge kWh',
  `sph_bat_discharge_today_kwh`         double       DEFAULT NULL COMMENT 'Battery discharged today kWh',
  `sph_bat_discharge_total_kwh`         double       DEFAULT NULL COMMENT 'Battery total discharge kWh',
  `sph_fault_code`                      smallint(5) unsigned DEFAULT NULL COMMENT 'Growatt reg 31005 (0=no fault)',
  `sph_fault_sub_code`                  smallint(5) unsigned DEFAULT NULL COMMENT 'Growatt reg 31006',
  `sph_grid_power_w`                    double       DEFAULT NULL COMMENT 'Growatt reg 35 REG_AC_POWER_H: unsigned inverter AC output W (NOT net grid; see sph_grid_meter_power_w)',
  `sph_grid_meter_power_w`              double       DEFAULT NULL COMMENT 'Growatt reg 31112 REG_AC_METER_POWER: signed net grid W (+import, -export), meter read in the same 60s poll as PV/battery so the flow diagram balances',
  `sph_pv_energy_today_kwh`             double       DEFAULT NULL COMMENT 'PV produced today kWh',
  `sph_pv_energy_total_kwh`             double       DEFAULT NULL COMMENT 'PV produced total kWh',
  `sph_pv_power_1_w`                    double       DEFAULT NULL COMMENT 'PV string 1 power W',
  `sph_pv_power_2_w`                    double       DEFAULT NULL COMMENT 'PV string 2 power W',
  `sph_pv_power_tot_w`                  double       DEFAULT NULL COMMENT 'Total PV power W',
  `sph_pv_voltage_1_v`                  float        DEFAULT NULL COMMENT 'PV string 1 voltage V',
  `sph_pv_voltage_2_v`                  float        DEFAULT NULL COMMENT 'PV string 2 voltage V',
  `sph_temp_c`                          float        DEFAULT NULL COMMENT 'Inverter temperature °C',
  `used_energy_today_kwh`               double       DEFAULT NULL,
  `honeywell_ot_boiler_air_pressure_fault` tinyint(1) DEFAULT NULL,
  `honeywell_ot_boiler_ch_mode`         tinyint(1)   DEFAULT NULL COMMENT 'CH active',
  `honeywell_ot_boiler_diagnostic`      tinyint(1)   DEFAULT NULL COMMENT 'Diagnostic active',
  `honeywell_ot_boiler_fault`           tinyint(1)   DEFAULT NULL COMMENT 'Fault active',
  `honeywell_ot_boiler_flame`           tinyint(1)   DEFAULT NULL COMMENT 'Flame on/off',
  `honeywell_ot_boiler_flame_duty_perc` float        DEFAULT NULL COMMENT 'Burner duty cycle %',
  `honeywell_ot_boiler_flame_freq_per_h` float       DEFAULT NULL COMMENT 'Burner starts per hour',
  `honeywell_ot_boiler_flame_off_min`   float        DEFAULT NULL COMMENT 'Flame off-time per cycle min',
  `honeywell_ot_boiler_flame_on_min`    float        DEFAULT NULL COMMENT 'Flame on-time per cycle min',
  `honeywell_ot_boiler_flow_t_c`        float        DEFAULT NULL COMMENT 'Boiler flow temperature °C',
  `honeywell_ot_boiler_gas_flame_fault` tinyint(1)   DEFAULT NULL,
  `honeywell_ot_boiler_low_water_pressure` tinyint(1) DEFAULT NULL,
  `honeywell_ot_boiler_oem_fault_code`  smallint(6)  DEFAULT NULL,
  `honeywell_ot_boiler_outside_t_c`     float        DEFAULT NULL COMMENT 'Outside temperature °C',
  `honeywell_ot_boiler_rel_mod_perc`    float        DEFAULT NULL COMMENT 'Relative modulation %',
  `honeywell_ot_boiler_return_t_c`      float        DEFAULT NULL COMMENT 'Boiler return temperature °C',
  `honeywell_ot_boiler_water_over_temp` tinyint(1)   DEFAULT NULL,
  `honeywell_ot_heater0_action`         varchar(20)  DEFAULT NULL COMMENT 'heating / idle',
  `honeywell_ot_heater0_flow_min_c`     float        DEFAULT NULL COMMENT 'Min flow temperature °C',
  `honeywell_ot_heater0_override_flow`  tinyint(1)   DEFAULT NULL,
  `honeywell_ot_heater0_override_on`    tinyint(1)   DEFAULT NULL,
  `honeywell_ot_heater0_return_t_c`     float        DEFAULT NULL,
  `honeywell_ot_heater0_room_setpoint_c` float       DEFAULT NULL,
  `honeywell_ot_heater0_room_t_c`       float        DEFAULT NULL,
  `honeywell_ot_heater0_suspended`      tinyint(1)   DEFAULT NULL,
  -- The flow target the OTThing CALCULATES and sends to the heat pump (curve output). In
  -- Repeater+override it replaces the Honeywell TSet towards the heat pump (read_otthing).
  -- Shadow pair with wp_shadow_flow_target_c.
  `honeywell_ot_flow_setpoint_c`        float        DEFAULT NULL COMMENT 'OTThing curve-output = WP-aanvoer-target °C (heatercircuit.flowsetpoint)',
  -- wp_shadow_*: what pi5new WOULD send, DRY (wp_control). Overnight comparison with the OTThing
  -- before chSetTemp1 control went live; room/set = pi5new's inputs, flow_target = the 6-point
  -- weather curve.
  `wp_shadow_room_t_c`                  float        DEFAULT NULL COMMENT 'pi5new input: gemeten kamertemp °C (= roomunit.room_t)',
  `wp_shadow_room_set_c`                float        DEFAULT NULL COMMENT 'pi5new input: kamer-setpoint °C (= Honeywell roomunit.room_set_t)',
  `wp_shadow_outside_c`                 float        DEFAULT NULL COMMENT 'pi5new input: buitentemp °C waarop de curve rekent (HA-sensor, KNMI-fallback)',
  -- Outdoor humidity from the same zigbee2mqtt sensor (2026-11-25): input of the defrost model, logged so
  -- the humidity term can be refitted on a full winter (it rests on 10 days of HA history so far).
  `wp_shadow_outside_rh_pct`            float        DEFAULT NULL COMMENT 'outdoor relative humidity % (z2m sensor 5)',
  -- Upstairs buffer zone (wp_control, 2026-11-26, logging only): the unheated first-floor landing is open
  -- to the heated ground floor via the stairwell; above it sits an uninsulated attic. Landing vs attic
  -- measures the heat lost through that ceiling, and gives the house model a measured upstairs temperature.
  `upstairs_landing_t_c`                float        DEFAULT NULL COMMENT 'first-floor landing °C (z2m, wp_control, logging only)',
  `upstairs_landing_rh_pct`             float        DEFAULT NULL COMMENT 'first-floor landing relative humidity %',
  `attic_t_c`                           float        DEFAULT NULL COMMENT 'uninsulated attic above the landing °C (z2m, wp_control)',
  `attic_rh_pct`                        float        DEFAULT NULL COMMENT 'attic relative humidity %',
  `wp_shadow_flow_target_c`             float        DEFAULT NULL COMMENT 'pi5new BEREKENDE aanvoer-target °C (6-punts curve; bij control_live=1 ook verstuurd via chSetTemp1)',
  `wp_cmd_heat`                         tinyint(1)   DEFAULT NULL COMMENT 'pi5new aan/uit-besluit: 1=heat gecommandeerd (chMode1=heat), 0=off (chMode1=off)',
  `wp_cmd_boost_c`                      float        DEFAULT NULL COMMENT 'pi5new room-comp boost °C bovenop de curve = P+I samen (gecapt op WP_ROOMCOMP_MAX en de ruimte tot WP_FLOW_CAP)',
  `wp_cmd_i_c`                          float        DEFAULT NULL COMMENT 'pi5new room-comp I-term apart °C (gedempte integrator: bloedt af bij nadering setpoint + anti-windup); boost = P + dit. Tunen Ki/demping',
  -- WP planner (wp_control, 2026-11-03): the decision of the model-based planner for this interval.
  -- mode 0 = shadow (planned + logged, the rules drove the heat pump), 1 = live (the plan drove it),
  -- 2 = live but the planner failed and the rules took over. The whole plan per quarter is in wp_plan.
  `wp_plan_mode`                        tinyint(1)   DEFAULT NULL COMMENT 'planner: 0 shadow, 1 live, 2 live fell back to rules',
  `wp_plan_q_kw`                        float        DEFAULT NULL COMMENT 'planned heat for the current quarter (kW)',
  `wp_plan_elec_kw`                     float        DEFAULT NULL COMMENT 'planned electricity for the current quarter (kW, model COP)',
  `wp_plan_room_c`                      float        DEFAULT NULL COMMENT 'room the plan expects at the end of the current quarter (°C)',
  `wp_plan_mass_c`                      float        DEFAULT NULL COMMENT 'estimated building-mass temperature (observer on the measured room, °C)',
  -- Defrost model (2026-11-25): the plan subtracts the expected defrost loss from the heat that reaches
  -- the house. defrost_kw is that expectation for the current quarter; frost_ice/frost_eta are a frost
  -- accumulator (expected defrosts summed over running time since the last one) and the moment it
  -- predicts the next defrost. Logged, not planned on: kept so the prediction can be scored against
  -- the defrosts that actually happen.
  `wp_plan_defrost_kw`                  float        DEFAULT NULL COMMENT 'expected defrost loss while running, current quarter (kW)',
  `wp_plan_frost_ice`                   float        DEFAULT NULL COMMENT 'frost accumulator since the last defrost (1 = defrost due)',
  `wp_plan_frost_eta`                   datetime     DEFAULT NULL COMMENT 'predicted time of the next defrost',
  `honeywell_ot_thermo_ch_enable`       tinyint(1)   DEFAULT NULL COMMENT 'CH enabled',
  `honeywell_ot_thermo_ch_set_t_c`      float        DEFAULT NULL COMMENT 'Thermostat CH setpoint °C',
  `honeywell_ot_thermo_max_rel_mod_perc` float       DEFAULT NULL,
  `honeywell_ot_thermo_otc_active`      tinyint(1)   DEFAULT NULL COMMENT 'Outside temperature compensation active',
  `honeywell_ot_thermo_room_set_t_c`    float        DEFAULT NULL COMMENT 'Room setpoint °C',
  `honeywell_ot_thermo_room_t_c`        float        DEFAULT NULL COMMENT 'Room temperature °C',
  `honeywell_ot_thermo_smart_power`     varchar(20)  DEFAULT NULL,
  -- roomunit = the PHYSICAL Honeywell clock thermostat, read through the OTThing slave interface
  -- (enableSlave). This is the real thermostat; honeywell_ot_thermo_* is the OTThing->heat pump
  -- command side. wp_control uses set_t as the comfort dial (the knob a person turns) and
  -- ch_set/ch_enable to detect a manual "bump". (read_otthing)
  `otthing_roomunit_set_t_c`            float        DEFAULT NULL COMMENT 'Honeywell kamer-setpoint °C (comfort-dial)',
  `otthing_roomunit_room_t_c`           float        DEFAULT NULL COMMENT 'Honeywell gemeten kamertemp °C',
  `otthing_roomunit_ch_set_t_c`         float        DEFAULT NULL COMMENT 'Flow die de Honeywell zelf zou vragen °C',
  `otthing_roomunit_ch_enable`          tinyint(1)   DEFAULT NULL COMMENT 'Honeywell vraagt warmte',
  PRIMARY KEY (`id`),

  -- UNIQUE, not just an index: it is what makes one row per 5-minute bucket possible, so every
  -- service can INSERT ... ON DUPLICATE KEY UPDATE its own columns on its own interval instead
  -- of writing to "the newest row" and hoping it is the right one. See tools/migrate_energy_ts_bucket.py.
  UNIQUE KEY `idx_ts` (`ts`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;


-- ---------------------------------------------------------------------------
-- battery_schedule
-- ---------------------------------------------------------------------------
-- Written by battery_optimizer every 15 minutes (192 rows per run, one per
-- quarter-hour slot over the next 48 hours).
-- Read by read_growatt to determine the current inverter action.
-- ---------------------------------------------------------------------------
-- wp_plan: the WP planner's latest plan per quarter (wp_control/wp_planner.py). Rewritten from the
-- current quarter on every 5-min cycle, so past rows are the last plan that existed for them. The
-- battery optimiser reads elec_kwh as the heat pump's load instead of estimating it from history,
-- so battery and heat pump plan around the same picture.
CREATE TABLE IF NOT EXISTS `wp_plan` (
  `slot_dt`    datetime   NOT NULL COMMENT 'quarter start (local time)',
  `heat_kwh`   float      DEFAULT NULL COMMENT 'planned heat in this quarter (kWh)',
  `elec_kwh`   float      DEFAULT NULL COMMENT 'planned electricity in this quarter (kWh)',
  `room_c`     float      DEFAULT NULL COMMENT 'room the plan expects at the end of the quarter',
  `on_flag`    tinyint(1) DEFAULT NULL COMMENT '1 = heat pump planned on',
  `created_at` datetime   NOT NULL COMMENT 'when this plan was made',
  `tmin_c`     float      DEFAULT NULL COMMENT 'comfort floor the plan had to keep (WP_COMFORT_MIN, bump/lowering included), NULL = none',
  `price_eur_kwh` float   DEFAULT NULL COMMENT 'price the planner used (as known then: proxy before day-ahead is published)',
  `t_out_c`    float      DEFAULT NULL COMMENT 'outside temperature the planner used (KNMI forecast, bias-corrected to sensor 5)',
  PRIMARY KEY (`slot_dt`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;

-- wp_plan_snapshot: the WP plan as it stood at 00:00, 06:00, 12:00 and 18:00 (first cycle of each
-- 6 h block). wp_plan is overwritten every 5 min, so only these copies show what the planner
-- expected hours ahead -- the real test of the house model ("planned at 06:00" vs measured).
CREATE TABLE IF NOT EXISTS `wp_plan_snapshot` (
  `snap_dt`       datetime   NOT NULL COMMENT 'start of the 6 h block the copy was taken in',
  `slot_dt`       datetime   NOT NULL COMMENT 'quarter start',
  `heat_kwh`      float      DEFAULT NULL,
  `elec_kwh`      float      DEFAULT NULL,
  `room_c`        float      DEFAULT NULL,
  `on_flag`       tinyint(1) DEFAULT NULL,
  `tmin_c`        float      DEFAULT NULL,
  `price_eur_kwh` float      DEFAULT NULL,
  `t_out_c`       float      DEFAULT NULL,
  PRIMARY KEY (`snap_dt`, `slot_dt`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;

CREATE TABLE IF NOT EXISTS `battery_schedule` (
  `id`                  bigint(20)   NOT NULL AUTO_INCREMENT,
  `created_at`          datetime     NOT NULL COMMENT 'Timestamp of the optimiser run',
  `slot_dt`             datetime     NOT NULL COMMENT 'Quarter-hour slot start (local time)',
  `action`              varchar(30)  NOT NULL COMMENT 'Canonical action: LOAD_FIRST | BATTERY_FIRST+CHARGE | BATTERY_FIRST+PV_CHARGE | BATTERY_FIRST+DISCHARGE | STANDBY',
  `charge_kw`           float        DEFAULT NULL COMMENT 'Scheduled charge power kW (0 if not charging)',
  `price_eur_kwh`       float        DEFAULT NULL COMMENT 'All-in IMPORT price EUR/kWh for this slot (EPEX + purchase fee + energy tax, incl. VAT; HourSlot.import_price). Not the bare spot price: that is electricity_prices.markttarief_kwh. wp_control and wp_planner read this column as the cost of their electricity',
  `pv_kwh`              float        DEFAULT NULL COMMENT 'Forecast PV generation kWh',
  `load_kwh`            float        DEFAULT NULL COMMENT 'Forecast household load kWh',
  `soc_start_pct`       float        DEFAULT NULL COMMENT 'Predicted SoC at slot start %',
  `soc_end_pct`         float        DEFAULT NULL COMMENT 'Predicted SoC at slot end %',
  `grid_kwh`            float        DEFAULT NULL COMMENT 'Net grid energy kWh (+ import, − export)',
  `cost_eur`            float        DEFAULT NULL COMMENT 'Slot energy cost EUR',
  `applied`             tinyint(4)   DEFAULT 0   COMMENT '1 if read_growatt applied this slot',
  `rollback_conf`       text         DEFAULT NULL COMMENT 'Previous inverter state (JSON) for rollback',
  `forecast_temp_c`     float        DEFAULT NULL COMMENT 'Forecast temperature °C (for HP load model)',
  `ref_temp_c`          float        DEFAULT NULL COMMENT 'Reference temperature °C from load history',
  `ev_kwh`              float        DEFAULT NULL COMMENT 'EV charge allocated to this slot kWh',
  `pv_curtail_kwh`      float        DEFAULT NULL COMMENT 'PV curtailed in this slot kWh',
  `solver_status`       varchar(20)  DEFAULT NULL COMMENT 'OK | MILP_FAILED | FALLBACK',
  `bat_kwh`             float        DEFAULT NULL COMMENT 'DC battery change kWh (+ charging, − discharging)',
  `cloud_cover_pct`     float        DEFAULT NULL COMMENT 'Forecast cloud cover %',
  `ghi_ratio`           float        DEFAULT NULL COMMENT 'GHI / clear-sky GHI ratio [0..1]',
  `gti_east_wm2`        float        DEFAULT NULL COMMENT 'KNMI GTI east string W/m²',
  `gti_west_wm2`        float        DEFAULT NULL COMMENT 'KNMI GTI west string W/m²',
  `pv_source`           varchar(20)  DEFAULT NULL COMMENT 'GTI_KNMI | GHI_OM | CLEARSKY',
  `hp_correction_kwh`   float        DEFAULT NULL COMMENT 'Heat pump load correction kWh (heating delta vs reference temp)',
  `hp_reserved_kwh`     float        DEFAULT NULL COMMENT 'Total kWh reserved for the heat pump: its share of the load profile (from sparrow_input_power_w, same weighting) + hp_correction_kwh. Display split only; already inside load_kwh. Added 2026-10-26: the correction alone (1.12 kWh) looked like the whole WP reservation on a ~10 kWh day',
  `cooling_correction_kwh` float     DEFAULT NULL COMMENT 'Airco load correction kWh (cooling delta vs temp-blind profile, CDH regression, clamped 0.7-1.4)',
  `total_om_raw_kwh`    float        DEFAULT NULL COMMENT 'Total OM-raw GHI forecast for this day kWh',
  `total_optimizer_kwh` float        DEFAULT NULL COMMENT 'Total optimizer PV forecast for this day kWh',
  -- Clear-sky reference line: what THIS array yields on a cloudless day at this solar elevation,
  -- fitted from its own clear days (pv_clearsky_build.py). Display only — the LP never reads it.
  -- The east/west pair splits the same line per roof half, which is how the asymmetric horizon
  -- (something blocks the east roof until ~08:30; the west has no counterpart) becomes visible.
  -- They do not sum exactly to pv_clearsky_kwh: each half gets its own lift to the 90th percentile
  -- of residuals, and the sum of two ceilings sits above the ceiling of the sum.
  -- NULL on slots written before 2026-08-15 and on any run with an older calibration file.
  `pv_clearsky_kwh`     float        DEFAULT NULL COMMENT 'Clear-sky PV for this slot kWh (whole array, reference only)',
  `pv_clearsky_east_kwh` float       DEFAULT NULL COMMENT 'Clear-sky PV east roof half kWh (display only)',
  `pv_clearsky_west_kwh` float       DEFAULT NULL COMMENT 'Clear-sky PV west roof half kWh (display only)',
  -- Ownership of the EV smart plug: 1 on the slots around the moment the optimiser switched it on.
  -- Lets the optimiser switch OFF only a plug it switched on itself, never one turned on by hand or
  -- by HA. Lives here rather than in its own table for history only; long added by hand, until
  -- 2026-11-22 not created by ensure_schedule_table() nor documented, so a rebuilt table silently
  -- disabled plug control (both helpers just log a warning and report "not ours").
  `ev_plug_control`     tinyint(4)   DEFAULT 0   COMMENT '1 = optimiser owns the EV plug around this slot (see set_ev_plug_control_flag)',

  PRIMARY KEY (`id`),
  KEY `slot_dt` (`slot_dt`),
  KEY `created_at` (`created_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;


-- ---------------------------------------------------------------------------
-- pv_om_forecast
-- ---------------------------------------------------------------------------
-- Per-quarter OM-raw (pure Open-Meteo GHI) PV forecast curve, one row per slot.
-- Written by battery_optimizer every run (upsert: latest snapshot only) so the
-- dashboards read the OM-raw reference line from the DB (≤15 min old) instead of
-- calling Open-Meteo themselves. Covers today + tomorrow.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `pv_om_forecast` (
  `slot_dt`     datetime  NOT NULL COMMENT 'Quarter-hour slot start (local time)',
  `om_raw_kwh`  float     DEFAULT NULL COMMENT 'OM-raw PV forecast for this slot kWh',
  `created_at`  datetime  NOT NULL COMMENT 'Timestamp of the optimiser run that wrote this',

  PRIMARY KEY (`slot_dt`),
  KEY `created_at` (`created_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;


-- ---------------------------------------------------------------------------
-- electricity_prices
-- ---------------------------------------------------------------------------
-- Quarter-hour or hourly EPEX spot prices (incl. 21% VAT).
-- Written by battery_optimizer; used by battery_optimizer and dashboards.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `electricity_prices` (
  `ts`                  datetime        NOT NULL COMMENT 'Slot timestamp local time Europe/Amsterdam',
  `markttarief_kwh`     decimal(8,6)    NOT NULL COMMENT 'EPEX spot incl. VAT EUR/kWh (via EnergyZero)',

  PRIMARY KEY (`ts`),
  KEY `idx_ts` (`ts`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;


-- ---------------------------------------------------------------------------
-- alert_latch
-- ---------------------------------------------------------------------------
-- One row per alert key. Written by common/battery_alert.py (read_seplos,
-- control_growatt and wp_control). Tracks active/cleared state and acknowledgement by the user.
-- wp_control's wp_hw_setpoint_low (2026-11-15): the Honeywell knob is below WP_OVERRIDE_THRESHOLD while the
-- room nears knob + 0.5, where the heat pump stops itself (it sees the knob as OpenTherm ID16).
-- Key prefix picks the WordPress tile and page: pv_* = solar panels, wp_* = heat pump (also transfer_p60's
-- wp_p60_feed_frozen, renamed from p60_feed_frozen 2026-12-11 because it lit the battery tile), cv_* = CV boiler,
-- the rest = house battery.
-- Read by WordPress battery page and homepage tile shortcode.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `alert_latch` (
  `id`              bigint(20)   NOT NULL AUTO_INCREMENT,
  `ts`              datetime     DEFAULT NULL               COMMENT 'Event timestamp (trigger or clear)',
  `alert_key`       varchar(40)  NOT NULL                   COMMENT 'vdelta_taper | vmin_taper | soc_low_lock | vmin_low_lock',
  `active`          tinyint(1)   NOT NULL DEFAULT 0          COMMENT '1 = trigger event, 0 = clear event',
  `triggered_at`    datetime     DEFAULT NULL               COMMENT 'Set for trigger events',
  `cleared_at`      datetime     DEFAULT NULL               COMMENT 'Set for clear events',
  `message`         varchar(255) DEFAULT NULL               COMMENT 'Event message',
  `acknowledged`    tinyint(1)   NOT NULL DEFAULT 0          COMMENT '1 after user clicks "Gezien" in WordPress',
  `acknowledged_at` datetime     DEFAULT NULL,

  PRIMARY KEY (`id`),
  KEY `idx_alert_key` (`alert_key`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;


-- ---------------------------------------------------------------------------
-- fixed_costs
-- ---------------------------------------------------------------------------
-- Fixed daily costs per period (valid_from / valid_until).
-- Updated manually when the energy supplier or grid operator changes tariffs.
-- NULL valid_until means the row is currently active.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `fixed_costs` (
  `id`                                int(11)      NOT NULL AUTO_INCREMENT,
  `valid_from`                        date         NOT NULL,
  `valid_until`                       date         DEFAULT NULL COMMENT 'NULL = currently active',
  `elec_leveringskosten_day`          decimal(8,6) NOT NULL COMMENT 'Powerpeers fixed delivery costs electricity EUR/day incl. VAT',
  `gas_leveringskosten_day`           decimal(8,6) NOT NULL COMMENT 'Powerpeers fixed delivery costs gas EUR/day incl. VAT',
  `vermindering_energiebelasting_day` decimal(8,6) NOT NULL COMMENT 'Energy tax reduction EUR/day incl. VAT (negative)',
  `elec_systeembeheer_day`            decimal(8,6) NOT NULL COMMENT 'Enexis grid capacity tariff electricity EUR/day incl. VAT',
  `gas_systeembeheer_day`             decimal(8,6) NOT NULL COMMENT 'Enexis grid capacity tariff gas EUR/day incl. VAT',

  PRIMARY KEY (`id`),
  KEY `idx_valid_from` (`valid_from`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;


-- ---------------------------------------------------------------------------
-- gas_prices
-- ---------------------------------------------------------------------------
-- Daily gas spot prices (incl. 21% VAT) via EnergyZero.
-- Written by battery_optimizer; used by cost calculations.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `gas_prices` (
  `date`            date         NOT NULL COMMENT 'Day local time',
  `markttarief_m3`  decimal(8,6) NOT NULL COMMENT 'Gas spot incl. VAT EUR/m³ via EnergyZero',

  PRIMARY KEY (`date`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;


-- ---------------------------------------------------------------------------
-- cost_simulation
-- ---------------------------------------------------------------------------
-- Per-run cost comparison: scenarios A/B/C/D vs. baseline and dynamic pricing.
-- Written by battery_optimizer every run; used by dashboard to track savings.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `cost_simulation` (
  `id`                      bigint(20)  NOT NULL AUTO_INCREMENT,
  `created_at`              datetime    NOT NULL COMMENT 'Timestamp of the optimiser run',
  `horizon_hours`           int(11)     NOT NULL COMMENT 'Forecast horizon used',
  `a_cost_eur`              float       DEFAULT NULL COMMENT 'Scenario A total cost EUR',
  `a_import_kwh`            float       DEFAULT NULL COMMENT 'Scenario A grid import kWh',
  `a_export_kwh`            float       DEFAULT NULL COMMENT 'Scenario A grid export kWh',
  `b_cost_eur`              float       DEFAULT NULL,
  `b_import_kwh`            float       DEFAULT NULL,
  `b_export_kwh`            float       DEFAULT NULL,
  `c_cost_eur`              float       DEFAULT NULL,
  `c_import_kwh`            float       DEFAULT NULL,
  `c_export_kwh`            float       DEFAULT NULL,
  `d_cost_eur`              float       DEFAULT NULL,
  `d_import_kwh`            float       DEFAULT NULL,
  `d_export_kwh`            float       DEFAULT NULL,
  `saving_vs_baseline_eur`  float       DEFAULT NULL COMMENT 'Saving vs. no-battery baseline EUR',
  `saving_dynamic_vs_fixed` float       DEFAULT NULL COMMENT 'Extra saving from dynamic vs. fixed pricing EUR',
  `pv_total_kwh`            float       DEFAULT NULL COMMENT 'Total PV production kWh in horizon',

  PRIMARY KEY (`id`),
  KEY `created_at` (`created_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;


-- ---------------------------------------------------------------------------
-- pv_solcast_forecast
-- ---------------------------------------------------------------------------
-- Per-quarter Solcast PV forecast, one row per slot (upsert: latest only).
-- Written by battery_optimizer when Solcast API is available.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `pv_solcast_forecast` (
  `slot_dt`    datetime  NOT NULL COMMENT 'Quarter-hour slot start (local time)',
  `pv_kwh`     float     DEFAULT NULL COMMENT 'Solcast PV forecast for this slot kWh',
  `created_at` datetime  NOT NULL COMMENT 'Timestamp of the optimiser run that wrote this',

  PRIMARY KEY (`slot_dt`),
  KEY `created_at` (`created_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;


-- ---------------------------------------------------------------------------
-- pv_cams_radiation
-- ---------------------------------------------------------------------------
-- Per-quarter CAMS radiation forecast cache (upsert: latest only).
-- Written by battery_optimizer as a fallback/comparison source next to Open-Meteo,
-- Solcast and the KNMI nowcast -- see pv_knmi_nowcast and the PV-forecast notes.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `pv_cams_radiation` (
  `slot_dt`    datetime  NOT NULL COMMENT 'Quarter-hour slot start (local time)',
  `pv_kwh`     float     DEFAULT NULL COMMENT 'PV estimate derived from the radiation for this slot kWh',
  `ghi_wh_m2`  float     DEFAULT NULL COMMENT 'Global horizontal irradiance for this slot Wh/m2',
  `created_at` datetime  NOT NULL COMMENT 'Timestamp of the optimiser run that wrote this',

  PRIMARY KEY (`slot_dt`),
  KEY `created_at` (`created_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;


-- ---------------------------------------------------------------------------
-- battery_debugging
-- ---------------------------------------------------------------------------
-- Per-cell voltage min/max for all 16 cells, one row per 5-minute interval.
-- Written by read_seplos. Separate from `energy` on purpose: 32 columns of cell-level
-- detail that only matter for cell-health analysis (drift, delta-IR, resting spread)
-- would otherwise bloat the table every service writes to.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `battery_debugging` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `ts` datetime    NOT NULL COMMENT '5-minute interval timestamp',

  -- one min/max pair per cell, 1..16
  `seplos_cel1_voltage_min_v`  float DEFAULT NULL,
  `seplos_cel1_voltage_max_v`  float DEFAULT NULL,
  `seplos_cel2_voltage_min_v`  float DEFAULT NULL,
  `seplos_cel2_voltage_max_v`  float DEFAULT NULL,
  `seplos_cel3_voltage_min_v`  float DEFAULT NULL,
  `seplos_cel3_voltage_max_v`  float DEFAULT NULL,
  `seplos_cel4_voltage_min_v`  float DEFAULT NULL,
  `seplos_cel4_voltage_max_v`  float DEFAULT NULL,
  `seplos_cel5_voltage_min_v`  float DEFAULT NULL,
  `seplos_cel5_voltage_max_v`  float DEFAULT NULL,
  `seplos_cel6_voltage_min_v`  float DEFAULT NULL,
  `seplos_cel6_voltage_max_v`  float DEFAULT NULL,
  `seplos_cel7_voltage_min_v`  float DEFAULT NULL,
  `seplos_cel7_voltage_max_v`  float DEFAULT NULL,
  `seplos_cel8_voltage_min_v`  float DEFAULT NULL,
  `seplos_cel8_voltage_max_v`  float DEFAULT NULL,
  `seplos_cel9_voltage_min_v`  float DEFAULT NULL,
  `seplos_cel9_voltage_max_v`  float DEFAULT NULL,
  `seplos_cel10_voltage_min_v` float DEFAULT NULL,
  `seplos_cel10_voltage_max_v` float DEFAULT NULL,
  `seplos_cel11_voltage_min_v` float DEFAULT NULL,
  `seplos_cel11_voltage_max_v` float DEFAULT NULL,
  `seplos_cel12_voltage_min_v` float DEFAULT NULL,
  `seplos_cel12_voltage_max_v` float DEFAULT NULL,
  `seplos_cel13_voltage_min_v` float DEFAULT NULL,
  `seplos_cel13_voltage_max_v` float DEFAULT NULL,
  `seplos_cel14_voltage_min_v` float DEFAULT NULL,
  `seplos_cel14_voltage_max_v` float DEFAULT NULL,
  `seplos_cel15_voltage_min_v` float DEFAULT NULL,
  `seplos_cel15_voltage_max_v` float DEFAULT NULL,
  `seplos_cel16_voltage_min_v` float DEFAULT NULL,
  `seplos_cel16_voltage_max_v` float DEFAULT NULL,

  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_ts` (`ts`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;


-- ---------------------------------------------------------------------------
-- pv_knmi_nowcast
-- ---------------------------------------------------------------------------
-- KNMI satellite-based solar radiation nowcast (0-4h ahead, 15-min steps).
-- Written by read_knmi. Since 2026-08-05 battery_optimizer overlays it on the AROME PV for
-- the first 0-4 h (PV_NOWCAST_OVERLAY); before that it was analysis-only.
-- Keyed on (run_dt, slot_dt) so every run is kept, which allows measuring accuracy per
-- lead time. Consumers wanting the freshest view take MAX(run_dt) per slot_dt.
-- pv_kwh carries the "nowcast" shading mask (pv_shade_mask) since 2026-11-10; older runs
-- carry the elevation-only horizon factor.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `pv_knmi_nowcast` (
  `run_dt`     datetime  NOT NULL COMMENT 'Nowcast run time (local time)',
  `slot_dt`    datetime  NOT NULL COMMENT 'Validity of this lead time = quarter-hour slot (local)',
  `ghi_wm2`    float     DEFAULT NULL COMMENT 'Global horizontal irradiance W/m2, 15-min average',
  `pv_kwh`     float     DEFAULT NULL COMMENT 'PV estimate for this slot kWh (GHI x kWp x cal x horizon)',
  `created_at` timestamp NULL DEFAULT current_timestamp(),

  PRIMARY KEY (`run_dt`,`slot_dt`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;


-- ---------------------------------------------------------------------------
-- pv_shade_mask
-- ---------------------------------------------------------------------------
-- PV correction factor per sun position: 5 deg azimuth x 1 deg elevation, one grid per
-- forecast source ('arome' = KNMI-AROME tilted irradiance, cap 1.0; 'nowcast' = KNMI
-- nowcast horizontal irradiance, cap 1.3). Written weekly by battery_optimizer
-- (pv_shade_fit.py), read by the optimizer and read_knmi through common/pv_shade.py.
-- Why per azimuth: the old correction knew only the sun's elevation and was calibrated in
-- June (morning sun NE, behind trees). In winter the same elevation comes from the SE (open)
-- and, in the afternoon, the SW (shaded) -- the forecast was 1.3-3x too low in the morning.
-- Each grid is fitted on its own source's forecast against the real yield on clear days, so a
-- factor holds the shading AND that source's own error by sun position; that is why the
-- optimizer drops the per-elevation r-calibration when the 'arome' mask is active.
-- Replaced as a whole per source in one transaction (DELETE + INSERT), so readers never see
-- half a grid. weight ~0 = no clear-day data near that point yet: the factor is then the old
-- elevation-only correction (the fit's prior). Older than 60 days = not used (fallback).
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `pv_shade_mask` (
  `source`    varchar(16) NOT NULL,
  `az_deg`    smallint(6) NOT NULL,
  `el_deg`    smallint(6) NOT NULL,
  `factor`    float       NOT NULL,
  `weight`    float       NOT NULL COMMENT 'sum of kernel weights: ~0 = prior only (no data here yet)',
  `fitted_at` datetime    NOT NULL,
  PRIMARY KEY (`source`,`az_deg`,`el_deg`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;


-- ---------------------------------------------------------------------------
-- predicted_grid_snapshot
-- ---------------------------------------------------------------------------
-- The optimiser's plan for a day, frozen once at the start of that day.
-- Written by battery_optimizer (--snapshot / the daily run); read by the dashboard to
-- draw the "predicted" line against the realised one.
-- Deliberately grid-only: cost_eur is the hard euro from and to the grid, NOT a
-- mark-to-market valuation of what is sitting in the battery. That is what makes the
-- predicted-vs-actual comparison honest -- both lines then measure the same thing.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `predicted_grid_snapshot` (
  `snapshot_date` date      NOT NULL COMMENT 'The day this plan is for',
  `slot_dt`       datetime  NOT NULL COMMENT 'Quarter-hour slot start (local time)',
  `action`        varchar(32) DEFAULT NULL COMMENT 'Planned action for this slot',
  `pv_kwh`        float     DEFAULT NULL COMMENT 'Forecast PV for this slot kWh',
  `load_kwh`      float     DEFAULT NULL COMMENT 'Forecast load for this slot kWh',
  `grid_kwh`      float     DEFAULT NULL COMMENT 'Planned net grid kWh (+ = import, - = export)',
  `cost_eur`      float     DEFAULT NULL COMMENT 'Planned grid cost for this slot EUR',
  `created_at`    timestamp NULL DEFAULT current_timestamp(),

  PRIMARY KEY (`snapshot_date`,`slot_dt`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;


-- ---------------------------------------------------------------------------
-- energy_tariffs
-- ---------------------------------------------------------------------------
-- Contract tariffs per period (valid_from / valid_until).
-- Updated manually when the energy supplier changes tariffs.
-- NULL valid_until means the row is currently active.
--
-- The ref_fixed_* columns are NOT a contract term and are never billed: they hold what a
-- fixed-price contract would have cost, so the battery_optimizer's "LP Cost Simulation" block
-- can price its C/D comparison scenarios. They live here rather than in a table of their own
-- because they are date-versioned for exactly the same reason as the real tariffs, and one
-- place to look beats two near-identical tables. They are deliberately NOT selected by
-- common/energy_cost.py's load_tariffs() column list, so read_p1 and the WordPress dashboard
-- cannot pick them up by accident.
--
-- NULL ref_fixed_import_eur_kwh means "no quote checked for this period"; the report then omits
-- C/D entirely instead of printing a stale figure. That is the failure this guards against: the
-- value sat hardcoded at 0.26 in the optimizer for a long time, undated and unsourced, and by
-- August 2026 it was below EVERY quarter of the live dynamic price — which made the headline
-- "A vs D" line permanently negative for reasons that had nothing to do with the battery.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `energy_tariffs` (
  `id`                              int(11)         NOT NULL AUTO_INCREMENT,
  `valid_from`                      date            NOT NULL,
  `valid_until`                     date            DEFAULT NULL COMMENT 'NULL = currently active',
  `elec_inkoopvergoeding_kwh`       decimal(8,6)    NOT NULL COMMENT 'Purchase surcharge electricity incl. VAT EUR/kWh',
  `elec_energiebelasting_kwh`       decimal(8,6)    NOT NULL COMMENT 'Energy tax electricity incl. VAT EUR/kWh',
  `elec_verkoopvergoeding_kwh`      decimal(8,6)    NOT NULL COMMENT 'Feed-in surcharge electricity incl. VAT EUR/kWh',
  `saldering_active`                tinyint(1)      NOT NULL DEFAULT 1 COMMENT '1=net-metering active',
  `gas_inkoopvergoeding_m3`         decimal(8,6)    NOT NULL COMMENT 'Purchase surcharge gas incl. VAT EUR/m3',
  `gas_energiebelasting_m3`         decimal(8,6)    NOT NULL COMMENT 'Energy tax gas incl. VAT EUR/m3',
  `ref_fixed_import_eur_kwh`        decimal(8,6)    DEFAULT NULL COMMENT 'Reference FIXED contract: all-in import price incl. VAT EUR/kWh. Report-only (LP cost simulation C/D), never billed. NULL = no quote checked, report omits C/D.',
  `ref_fixed_export_eur_kwh`        decimal(8,6)    DEFAULT NULL COMMENT 'Reference FIXED contract: feed-in value EUR/kWh. Equals the import price while saldering lasts; from 2027-01-01 it does not, so re-check separately.',
  `ref_fixed_note`                  varchar(120)    DEFAULT NULL COMMENT 'Provenance + check date of the reference quote, e.g. "1-jaar vast, gecheckt 2026-08-18". Without it the number rots unnoticed.',

  PRIMARY KEY (`id`),
  KEY `idx_valid_from` (`valid_from`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;


-- ---------------------------------------------------------------------------
-- v_daily_cost  (VIEW)
-- ---------------------------------------------------------------------------
-- Per-day cost roll-up: the variable cost summed from `energy` (written per 5 min by
-- common/energy_cost.py) joined to the fixed daily cost valid on that date.
-- Read by the WordPress Energiekosten page on pi5; nothing in this repo consumes it.
--
-- The join is on the fixed_costs validity window, and the GROUP BY carries `f`.`id` so
-- a day on which the tariff period changes yields one row per period rather than
-- silently mixing two fixed rates into one day.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW `v_daily_cost` AS
SELECT
    CAST(`e`.`ts` AS date)                                AS `dag`,
    ROUND(SUM(`e`.`cost_elec_var_eur`), 4)                AS `var_elec_eur`,
    ROUND(SUM(`e`.`cost_gas_var_eur`), 4)                 AS `var_gas_eur`,
    ROUND(`f`.`elec_leveringskosten_day`
        + `f`.`elec_systeembeheer_day`
        + `f`.`vermindering_energiebelasting_day`, 4)     AS `fix_elec_eur`,
    ROUND(`f`.`gas_leveringskosten_day`
        + `f`.`gas_systeembeheer_day`, 4)                 AS `fix_gas_eur`,
    ROUND(SUM(`e`.`cost_elec_var_eur`)
        + `f`.`elec_leveringskosten_day`
        + `f`.`elec_systeembeheer_day`
        + `f`.`vermindering_energiebelasting_day`, 4)     AS `total_elec_eur`,
    ROUND(SUM(`e`.`cost_gas_var_eur`)
        + `f`.`gas_leveringskosten_day`
        + `f`.`gas_systeembeheer_day`, 4)                 AS `total_gas_eur`
FROM `energy` `e`
LEFT JOIN `fixed_costs` `f`
       ON CAST(`e`.`ts` AS date) >= `f`.`valid_from`
      AND (`f`.`valid_until` IS NULL OR CAST(`e`.`ts` AS date) <= `f`.`valid_until`)
GROUP BY CAST(`e`.`ts` AS date), `f`.`id`
ORDER BY CAST(`e`.`ts` AS date) DESC;

-- ---------------------------------------------------------------------------
-- calibration_log
-- ---------------------------------------------------------------------------
-- Time series of the monthly top-balance calibration, written by calibrate_seplos.
-- One session = one monthly calibration (session_id = start timestamp). The cadence is
-- adaptive: slow low down, 1x/s in the balancing zone (cell_max >= 3500 mV) so the top of
-- charge -- where the Seplos balancer finally runs and safety matters most -- is captured
-- at high resolution. source='db' (step a: read from the DB that read_seplos fills) or
-- 'bus' (step b: direct RS485 read, adds per-NTC temps + balancer bits). Deliberately its
-- OWN table: calibrate_seplos writes nowhere else, so it can never clobber another service.
-- Created by calibrate_seplos with CREATE TABLE IF NOT EXISTS; this is documentation only.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `calibration_log` (
    `id`             BIGINT AUTO_INCREMENT PRIMARY KEY,
    `session_id`     VARCHAR(32) NOT NULL,
    `ts`             DATETIME NOT NULL,
    `phase`          VARCHAR(16),          -- charge | absorb | done | idle | unknown
    `source`         VARCHAR(8),           -- 'db' (step a) | 'bus' (step b)
    `cel1_mv` INT, `cel2_mv` INT, `cel3_mv` INT, `cel4_mv` INT, `cel5_mv` INT, `cel6_mv` INT,
    `cel7_mv` INT, `cel8_mv` INT, `cel9_mv` INT, `cel10_mv` INT, `cel11_mv` INT, `cel12_mv` INT,
    `cel13_mv` INT, `cel14_mv` INT, `cel15_mv` INT, `cel16_mv` INT,
    `cell_min_mv`    INT,  `cell_max_mv` INT,  `cell_delta_mv` INT,
    `pack_v`         FLOAT, `pack_current_a` FLOAT, `soc_pct` FLOAT,
    `temp_cell_min_c` FLOAT, `temp_cell_max_c` FLOAT, `temp_env_c` FLOAT, `temp_mosfet_c` FLOAT,
    `sph_power_w`    FLOAT,
    `balancing_bits` VARCHAR(40),          -- bus-only (step b), NULL in step a
    `bms_vhigh`      VARCHAR(40),          -- BMS-own cell-Vhigh alarm (which cells); bus-only
    `guard`          VARCHAR(10),          -- ok | warn | hardstop
    `note`           VARCHAR(255),
    INDEX (`session_id`), INDEX (`ts`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- bms_command — the BMS standby decision (1 row, id=1), written by control_growatt every loop,
-- executed by read_seplos. A standby needs the Seplos PCS limits (0x1366/0x1367) at 0 A; read_seplos
-- is the sole user of the RS485 bus so it writes them, but control_growatt decides, because it knows
-- whether sph5k.conf (control_source=FILE) or the optimizer's plan is in charge and has applied its
-- SoC locks. read_seplos treats a row older than 600 s as "no standby" (normal limits, tapers still
-- protect). Added 2026-12-03: before, read_seplos read battery_schedule itself and a STANDBY in the
-- plan blocked a manual CHARGE in the file.
CREATE TABLE IF NOT EXISTS bms_command (
    `id`         TINYINT     NOT NULL PRIMARY KEY,   -- always 1
    `standby`    TINYINT(1)  NOT NULL,               -- 1 = hold BMS limits at 0 A
    `source`     VARCHAR(60) DEFAULT NULL,           -- e.g. FILE, DB:STANDBY, SOC-lock
    `updated_at` DATETIME    NOT NULL                -- refreshed every control_growatt loop
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- battery_soc_floor — adaptive LP SoC floor (1 row, id=1).
-- battery_optimizer ratchets floor_pct up (step SOC_FLOOR_STEP_PCT, cap SOC_FLOOR_CAP_PCT, at
-- most ~1 step per SOC_FLOOR_MIN_INTERVAL_H) when a vmin/vdelta taper fires near the bottom
-- (within SOC_FLOOR_PROX_PCT of the floor) -- to keep the weak cell #16 away from its knee until
-- the balance is restored. Back to base_pct happens BY HAND after a top balance, via
-- tools/reset_soc_floor.py. Why a table and not an env var: the raised floor must survive
-- restarts and be read by the optimizer on every run.
CREATE TABLE IF NOT EXISTS battery_soc_floor (
  id         TINYINT      PRIMARY KEY,
  floor_pct  FLOAT        NOT NULL,
  base_pct   FLOAT        NOT NULL,
  updated_at DATETIME,
  reason     VARCHAR(255)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
