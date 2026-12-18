"""
Formula Builder Module - Safe Expression Evaluator for Energy Analysis System

This module provides safe evaluation of mathematical formulas using predefined variables.
It can be used across incentives, tariffs, and solutions configurations.
"""

import ast
import operator
import math
import os
from typing import Dict, Any, Optional, Union, List
import json
from pathlib import Path

climate_data = None
state_rates_data = None

def _data_dir() -> Path:
    """Resolve data directory — respects DATA_DIR env var (set on Render), falls back to project-relative path."""
    env = os.environ.get('DATA_DIR')
    if env:
        return Path(env)
    return Path(__file__).parent.parent.parent / 'data'

# Load climate data at module level
def load_climate_data():
    """Load utilities climate data from JSON file"""
    try:
        data_path = _data_dir() / 'shared' / 'utilities.json'
        with open(data_path, 'r') as f:
            return json.load(f)
    except Exception as e:
        print(f"Warning: Could not load climate data: {e}")
        return {"utilities": {}}


def load_state_rates_data():
    """Load state rates for rate functions"""
    try:
        data_path = _data_dir() / 'shared' / 'state_rates.json'
        with open(data_path, 'r') as f:
            return json.load(f)
    except Exception as e:
        print(f"Warning: Could not load state rates: {e}")
        return {"gas_rates": {}, "electric_rates": {}}

# Load both at module initialization
climate_data = load_climate_data()
state_rates_data = load_state_rates_data()  # NEW


def reload_climate_data():
    """Reload climate data from disk — call after utilities.json is updated."""
    global climate_data
    climate_data = load_climate_data()


def reload_state_rates_data():
    """Reload state rates from disk — call after state_rates.json is updated."""
    global state_rates_data
    state_rates_data = load_state_rates_data()

# Climate data lookup functions
def HDD(utility_name):
    """
    Get Heating Degree Days (base 65°F) for a utility's service area.

    Args:
        utility_name: Name of the utility (as shown in tariff library)

    Returns:
        Annual heating degree days

    Raises:
        FormulaError: If utility not found in climate database
    """
    if utility_name not in climate_data['utilities']:
        raise FormulaError(
            f"Climate data not found for utility: '{utility_name}'. "
            f"Please add this utility to utilities.json before analyzing."
        )
    return climate_data['utilities'][utility_name]['hdd']


def SeasonalCOP(utility_name):
    """
    Get Seasonal Coefficient of Performance for heat pumps in utility's climate zone.

    Args:
        utility_name: Name of the utility (as shown in tariff library)

    Returns:
        Typical seasonal COP for commercial heat pumps

    Raises:
        FormulaError: If utility not found in climate database
    """
    if utility_name not in climate_data['utilities']:
        raise FormulaError(
            f"Climate data not found for utility: '{utility_name}'. "
            f"Please add this utility to utilities.json before analyzing."
        )
    return climate_data['utilities'][utility_name]['seasonal_cop']


def FuelRate(utility_name, fuel_type='natural_gas'):
    """
    Get fuel rate ($/unit) for utility's state and fuel type.
    Natural gas: $/therm. Propane and fuel oil: $/gallon.
    """
    if utility_name not in climate_data['utilities']:
        raise FormulaError(
            f"Climate data not found for utility: '{utility_name}'. "
            f"Please add this utility to utilities.json before analyzing."
        )
    state = climate_data['utilities'][utility_name]['state']
    rate_key_map = {
        'natural_gas': 'gas_rates',
        'propane':     'propane_rates',
        'fuel_oil':    'fuel_oil_rates'
    }
    rate_key = rate_key_map.get(fuel_type, 'gas_rates')
    if state not in state_rates_data.get(rate_key, {}):
        fuel_label = {'natural_gas': 'Natural Gas', 'propane': 'Propane', 'fuel_oil': 'Fuel Oil'}.get(fuel_type, fuel_type)
        raise FormulaError(f"{fuel_label} rate not configured for state: {state}")
    return state_rates_data[rate_key][state]


def ResidentialLoadFactor(utility_name):
    """
    Residential load factor for RPLC peak kW estimation.
    Configurable per utility in utilities.json; defaults to 0.15 if absent.
    A value of 0 disables RPLC estimation for that utility.
    """
    if utility_name not in climate_data['utilities']:
        return 0.25
    val = climate_data['utilities'][utility_name].get('load_factor')
    return 0.25 if val is None else float(val)


def HeatingFraction(utility_name):
    """
    Estimate the fraction of a facility's annual kWh attributable to electric heating,
    derived from the utility's annual Heating Degree Days (HDD, base 65°F).
    Used for electric-resistive and electric-heat-pump HVAC savings calculations.

    Formula: min(0.60, HDD / 13000)
    Examples: 3,000 HDD → 23%  |  6,000 HDD → 46%  |  9,000 HDD → 60% (capped)
    """
    hdd = HDD(utility_name)
    return min(0.60, hdd / 13000.0)


def GasRate(utility_name):
    """
    Get commercial gas rate ($/therm) for utility's state.

    Args:
        utility_name: Name of the utility (as shown in tariff library)

    Returns:
        Gas rate in $/therm

    Raises:
        FormulaError: If utility or state rate not found
    """
    if utility_name not in climate_data['utilities']:
        raise FormulaError(
            f"Climate data not found for utility: '{utility_name}'. "
            f"Please add this utility to utilities.json before analyzing."
        )

    state = climate_data['utilities'][utility_name]['state']

    if state not in state_rates_data['gas_rates']:
        raise FormulaError(f"Gas rate not found for state: {state}")

    return state_rates_data['gas_rates'][state]


def ElectricRate(utility_name):
    """
    Get commercial electric rate ($/kWh) for utility's state.

    Args:
        utility_name: Name of the utility (as shown in tariff library)

    Returns:
        Electric rate in $/kWh

    Raises:
        FormulaError: If utility or state rate not found
    """
    if utility_name not in climate_data['utilities']:
        raise FormulaError(
            f"Climate data not found for utility: '{utility_name}'. "
            f"Please add this utility to utilities.json before analyzing."
        )

    state = climate_data['utilities'][utility_name]['state']

    if state not in state_rates_data['electric_rates']:
        raise FormulaError(f"Electric rate not found for state: {state}")

    return state_rates_data['electric_rates'][state]


def SolarYield(utility_name):
    """
    Get solar specific yield (kWh produced per kWdc per year) for a utility's service area.

    Args:
        utility_name: Name of the utility (as shown in tariff library)

    Returns:
        Solar yield in kWh/kWdc/year (e.g. 1150 for western MA, 1390 for central VA)

    Raises:
        FormulaError: If utility not found or solar_yield not configured
    """
    if utility_name not in climate_data['utilities']:
        raise FormulaError(
            f"Climate data not found for utility: '{utility_name}'. "
            f"Please add this utility to utilities.json before analyzing."
        )
    val = climate_data['utilities'][utility_name].get('solar_yield')
    if val is None:
        raise FormulaError(
            f"solar_yield not configured for utility: '{utility_name}'. "
            f"Please add it in the Utility Registry admin page."
        )
    return float(val)


def ExportCreditRate(utility_name):
    """
    Get the export credit rate for a utility — the fraction of the retail $/kWh rate
    credited for kWh exported to the grid (net metering or VDER value stack).

    Args:
        utility_name: Name of the utility (as shown in tariff library)

    Returns:
        Export credit rate as a fraction (e.g. 1.0 = full retail net metering, 0.30 = avoided cost)

    Raises:
        FormulaError: If utility not found or export_credit_rate not configured
    """
    if utility_name not in climate_data['utilities']:
        raise FormulaError(
            f"Climate data not found for utility: '{utility_name}'. "
            f"Please add this utility to utilities.json before analyzing."
        )
    val = climate_data['utilities'][utility_name].get('export_credit_rate')
    if val is None:
        raise FormulaError(
            f"export_credit_rate not configured for utility: '{utility_name}'. "
            f"Please add it in the Utility Registry admin page."
        )
    return float(val)

def Segment(utility_name, rate_class_name):
    """
    Rate class segment ("residential" or "business") for a given utility +
    rate class, read fresh from tariff_library.json on every call rather
    than cached at module load like climate_data/state_rates_data — a stale
    cache here would need its own reload wired into every tariff-admin save
    path, and tariff_library.json is small enough that a fresh read per
    formula call is cheap. Returns None if the utility/rate_class pair isn't
    found, so an unrecognized pair never raises — callers should treat None
    as "unknown, assume non-residential" the same way a missing segment in
    the data itself would.
    """
    try:
        path = _data_dir() / 'shared' / 'tariff_library.json'
        with open(path, 'r') as f:
            data = json.load(f)
    except Exception:
        return None
    for rc in data.get('rate_classes', []):
        if rc.get('utility') == utility_name and rc.get('rate_class') == rate_class_name:
            return rc.get('segment')
    return None


def LoadFactor(annual_kwh, peak_kw):
    """
    Compute load factor (annual_kwh / (peak_kw * 8760)), clamped to [0.10, 0.90].
    Returns the floor (0.10) if peak_kw is zero or negative.
    """
    if peak_kw <= 0:
        return 0.10
    return max(0.10, min(0.90, annual_kwh / (peak_kw * 8760)))


class FormulaError(Exception):
    """Custom exception for formula evaluation errors"""
    pass

class FormulaBuilder:
    """
    Safe formula evaluator for energy analysis calculations.

    Supports mathematical expressions using predefined variables and functions.
    Uses AST parsing to prevent code injection attacks.
    """

    # Predefined variables with descriptions
    VARIABLES = {
        'capex': 'Solution capital expenditure',
        'annual_kwh': 'Facility annual kWh usage',
        'peak_kw': 'Facility peak demand',
        'capacity': 'Solution capacity',
        'annual_savings': 'Projected annual savings',
        'lifetime_years': 'Solution lifetime',
        'opex': 'Annual operating expense',
        'sheddable_kw': 'Facility sheddable load',
        'utility': 'Facility utility provider name',  # NEW
        'rate_class': 'Utility rate class/tariff',  # ADDED THIS
        'annual_gas_therms': 'Annual fuel usage (therms for gas, gallons for propane/fuel oil)',
        'fuel_type': 'Fuel type: natural_gas, propane, fuel_oil, electric_resistive, or electric_heat_pump',
        'fuel_kwh_per_unit': 'Energy content per unit of fuel (kWh/therm or kWh/gallon)',
        'kwh_reduction': 'Annual kWh reduction from solution',        # NEW
        'ncp_reduction_kw': 'Non-coincident peak demand reduction',   # NEW
        'cp_reduction_kw': 'Coincident peak demand reduction',      #NEW
        'total_kwh_rate': 'Total cost per kWh ($/kWh)',           # ADDED
        'total_ncp_rate': 'Total annual cost per NCP kW ($/kW)',  # ADDED
        'total_cp_rate': 'Total annual cost per CP kW ($/kW)',    # ADDED
        'solar_capacity_kw': 'Solar roof scan capacity in kW — capacity formulas only, not available in incentive formulas (None if no scan; use as: solar_capacity_kw if solar_capacity_kw else ...)',
        'non_demand_rate_class': 'True if this rate class is flagged as a business non-demand tariff (no demand charge)',
    }

    # Safe mathematical operators
    OPERATORS = {
        ast.Add: operator.add,
        ast.Sub: operator.sub,
        ast.Mult: operator.mul,
        ast.Div: operator.truediv,
        ast.Pow: operator.pow,
        ast.Mod: operator.mod,
        ast.FloorDiv: operator.floordiv,
        ast.USub: operator.neg,
        ast.UAdd: operator.pos,
    }

    # Safe mathematical functions
    FUNCTIONS = {
        'min': min,
        'max': max,
        'exp': math.exp,
        'HDD': HDD,
        'SeasonalCOP': SeasonalCOP,
        'FuelRate': FuelRate,
        'GasRate': GasRate,
        'ElectricRate': ElectricRate,
        'SolarYield': SolarYield,
        'ExportCreditRate': ExportCreditRate,
        'HeatingFraction': HeatingFraction,
        'ResidentialLoadFactor': ResidentialLoadFactor,
        'LoadFactor': LoadFactor,
        'Segment': Segment,
    }

    FUNCTION_DESCRIPTIONS = {
        'min': 'Smaller of two values — min(a, b)',
        'max': 'Larger of two values — max(a, b)',
        'exp': 'e raised to a power — exp(x)',
        'HDD': 'Heating degree days for utility climate zone — HDD(utility)',
        'SeasonalCOP': 'Heat pump seasonal coefficient of performance — SeasonalCOP(utility)',
        'FuelRate': 'Fuel rate $/therm or $/gal for utility\'s state — FuelRate(utility)',
        'GasRate': 'Natural gas rate $/therm for utility\'s state — GasRate(utility)',
        'ElectricRate': 'Average retail electric rate $/kWh for utility\'s state — ElectricRate(utility)',
        'SolarYield': 'Annual solar yield kWh/kWdc/yr for utility geography — SolarYield(utility)',
        'ExportCreditRate': 'Net metering export credit as fraction of retail rate (0–1) — ExportCreditRate(utility)',
        'HeatingFraction': 'Fraction of gas load used for space heating — HeatingFraction(utility)',
        'ResidentialLoadFactor': 'Typical residential load factor for utility — ResidentialLoadFactor(utility)',
        'LoadFactor': 'Load factor clamped to [0.10, 0.90] — LoadFactor(annual_kwh, peak_kw)',
        'Segment': '"residential" or "business" for a utility + rate class, or None if unrecognized — Segment(utility, rate_class)',
    }

    FUNCTION_MIN_ARGS = {
        'min': 2, 'max': 2, 'exp': 1,
        'HDD': 1, 'SeasonalCOP': 1, 'FuelRate': 1, 'GasRate': 1,
        'ElectricRate': 1, 'SolarYield': 1, 'ExportCreditRate': 1,
        'HeatingFraction': 1, 'ResidentialLoadFactor': 1,
        'LoadFactor': 2, 'Segment': 2,
    }

    # Safe comparison operators
    COMPARISONS = {
        ast.Eq: operator.eq,
        ast.NotEq: operator.ne,
        ast.Lt: operator.lt,
        ast.LtE: operator.le,
        ast.Gt: operator.gt,
        ast.GtE: operator.ge,
    }

    # Safe boolean operators
    BOOLEANS = {
        ast.And: lambda a, b: a and b,
        ast.Or: lambda a, b: a or b,
        ast.Not: operator.not_,
    }

    def __init__(self):
        """Initialize the formula builder"""
        pass

    def validate_formula(self, formula: str) -> Dict[str, Any]:
        """
        Validate a formula string and return validation results.

        Args:
            formula: The formula string to validate

        Returns:
            Dict with validation results: {
                'valid': bool,
                'error': str or None,
                'variables_used': list of str,
                'ast_tree': AST node or None
            }
        """
        result = {
            'valid': False,
            'error': None,
            'variables_used': [],
            'ast_tree': None
        }

        try:
            # Parse the formula
            tree = ast.parse(formula.strip(), mode='eval')
            result['ast_tree'] = tree

            # Extract variables and validate nodes
            variables_used = set()
            self._validate_node(tree.body, variables_used)

            result['variables_used'] = list(variables_used)
            result['valid'] = True

        except SyntaxError as e:
            result['error'] = f"Syntax error: {str(e)}"
        except FormulaError as e:
            result['error'] = str(e)
        except Exception as e:
            result['error'] = f"Validation error: {str(e)}"

        return result

    def _validate_node(self, node: ast.AST, variables_used: set) -> None:
        """
        Recursively validate AST nodes and collect variables.

        Args:
            node: AST node to validate
            variables_used: Set to collect variable names

        Raises:
            FormulaError: If node contains invalid operations
        """
        if isinstance(node, ast.Num):  # Python < 3.8
            pass
        elif isinstance(node, ast.Constant):  # Python >= 3.8
            pass
        elif isinstance(node, ast.Name):
            if node.id in self.FUNCTIONS:
                desc = self.FUNCTION_DESCRIPTIONS.get(node.id, '')
                example = desc.split(' — ')[-1] if ' — ' in desc else f'{node.id}(...)'
                raise FormulaError(
                    f"'{node.id}' is a function — call it with parentheses and an argument, e.g.: {example}"
                )
            if node.id not in self.VARIABLES:
                raise FormulaError(f"Unknown variable or function: '{node.id}'")
            variables_used.add(node.id)
        elif isinstance(node, ast.BinOp):
            if type(node.op) not in self.OPERATORS:
                raise FormulaError(f"Unsupported operator: {type(node.op).__name__}")
            self._validate_node(node.left, variables_used)
            self._validate_node(node.right, variables_used)
        elif isinstance(node, ast.UnaryOp):
            if type(node.op) not in self.OPERATORS:
                raise FormulaError(f"Unsupported unary operator: {type(node.op).__name__}")
            self._validate_node(node.operand, variables_used)
        elif isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name):
                raise FormulaError("Only simple function calls are allowed")
            if node.func.id not in self.FUNCTIONS:
                raise FormulaError(f"Unknown function: '{node.func.id}'")
            min_args = self.FUNCTION_MIN_ARGS.get(node.func.id, 0)
            if len(node.args) < min_args:
                desc = self.FUNCTION_DESCRIPTIONS.get(node.func.id, '')
                example = desc.split(' — ')[-1] if ' — ' in desc else f'{node.func.id}(...)'
                raise FormulaError(
                    f"'{node.func.id}' requires {min_args} argument(s) — e.g.: {example}"
                )
            for arg in node.args:
                self._validate_node(arg, variables_used)
        elif isinstance(node, ast.Compare):
            if not all(type(op) in self.COMPARISONS for op in node.ops):
                raise FormulaError("Unsupported comparison operator")
            self._validate_node(node.left, variables_used)
            for comparator in node.comparators:
                self._validate_node(comparator, variables_used)
        elif isinstance(node, ast.BoolOp):
            if type(node.op) not in self.BOOLEANS:
                raise FormulaError(f"Unsupported boolean operator: {type(node.op).__name__}")
            for value in node.values:
                self._validate_node(value, variables_used)
        elif isinstance(node, ast.IfExp):  # Ternary operator: a if b else c
            self._validate_node(node.test, variables_used)
            self._validate_node(node.body, variables_used)
            self._validate_node(node.orelse, variables_used)
        else:
            raise FormulaError(f"Unsupported node type: {type(node).__name__}")

    def evaluate_formula(self, formula: str, variables: Dict[str, Union[int, float, str]]) -> float:
        """
        Safely evaluate a formula with given variable values.

        Args:
            formula: The formula string to evaluate
            variables: Dictionary of variable name -> value

        Returns:
            The evaluated result as a float

        Raises:
            FormulaError: If evaluation fails or formula is invalid
        """
        # First validate the formula
        validation = self.validate_formula(formula)
        if not validation['valid']:
            raise FormulaError(f"Invalid formula: {validation['error']}")

        # Check all required variables are provided
        missing_vars = set(validation['variables_used']) - set(variables.keys())
        if missing_vars:
            raise FormulaError(f"Missing variables: {', '.join(missing_vars)}")

        # DEBUG: Print all variables being used
        print(f"\n=== Evaluating Formula1: {formula} ===")
        print("Variables provided:")
        for var_name in validation['variables_used']:
            print(f"  {var_name} = {variables[var_name]}")
        print()

        try:
            # Evaluate the AST tree
            result = self._evaluate_node(validation['ast_tree'].body, variables)

            # Ensure result is a number
            if isinstance(result, bool):
                result = float(result)  # Convert boolean to 1.0/0.0
            elif not isinstance(result, (int, float)):
                raise FormulaError(f"Formula must return a number, got {type(result).__name__}")

            # Check for invalid results
            if math.isnan(result):
                raise FormulaError("Formula resulted in NaN (Not a Number)")
            if math.isinf(result):
                raise FormulaError("Formula resulted in infinity")

            return float(result)

        except ZeroDivisionError:
            raise FormulaError("Division by zero in formula")
        except OverflowError:
            raise FormulaError("Numerical overflow in formula")
        except Exception as e:
            raise FormulaError(f"Evaluation error: {str(e)}")

    def _evaluate_node(self, node: ast.AST, variables: Dict[str, Union[int, float, str]]) -> Union[int, float, bool, str]:
        """
        Recursively evaluate AST nodes.

        Args:
            node: AST node to evaluate
            variables: Dictionary of variable values

        Returns:
            The evaluated value
        """
        if isinstance(node, ast.Num):  # Python < 3.8
            return node.n
        elif isinstance(node, ast.Constant):  # Python >= 3.8
            return node.value
        elif isinstance(node, ast.Name):
            if node.id in variables:
                return variables[node.id]
            elif node.id in self.FUNCTIONS:
                return self.FUNCTIONS[node.id]
            else:
                raise FormulaError(f"Undefined variable: {node.id}")
        elif isinstance(node, ast.BinOp):
            left = self._evaluate_node(node.left, variables)
            right = self._evaluate_node(node.right, variables)
            op_func = self.OPERATORS[type(node.op)]
            return op_func(left, right)
        elif isinstance(node, ast.UnaryOp):
            operand = self._evaluate_node(node.operand, variables)
            op_func = self.OPERATORS[type(node.op)]
            return op_func(operand)
        elif isinstance(node, ast.Call):
            func = self.FUNCTIONS[node.func.id]
            args = [self._evaluate_node(arg, variables) for arg in node.args]
            return func(*args)
        elif isinstance(node, ast.Compare):
            left = self._evaluate_node(node.left, variables)
            result = True
            for op, comparator in zip(node.ops, node.comparators):
                right = self._evaluate_node(comparator, variables)
                op_func = self.COMPARISONS[type(op)]
                if not op_func(left, right):
                    result = False
                    break
                left = right  # For chained comparisons like a < b < c
            return result
        elif isinstance(node, ast.BoolOp):
            values = [self._evaluate_node(value, variables) for value in node.values]
            if isinstance(node.op, ast.And):
                return all(values)
            elif isinstance(node.op, ast.Or):
                return any(values)
        elif isinstance(node, ast.IfExp):  # Ternary: a if b else c
            test = self._evaluate_node(node.test, variables)
            if test:
                return self._evaluate_node(node.body, variables)
            else:
                return self._evaluate_node(node.orelse, variables)
        else:
            raise FormulaError(f"Cannot evaluate node type: {type(node).__name__}")

    def get_variable_descriptions(self) -> Dict[str, str]:
        """Return available variables and their descriptions"""
        return self.VARIABLES.copy()

    def get_available_functions(self) -> List[str]:
        """Return list of available mathematical functions"""
        return list(self.FUNCTIONS.keys())

    def get_function_descriptions(self) -> Dict[str, str]:
        """Return available functions and their descriptions"""
        return self.FUNCTION_DESCRIPTIONS.copy()

    def test_formula(self, formula: str, test_variables: Optional[Dict[str, Union[int, float, str]]] = None) -> Dict[
        str, Any]:
        """
        Test a formula with sample values.

        Args:
            formula: Formula to test
            test_variables: Optional test values, defaults to reasonable sample values

        Returns:
            Dict with test results including validation and evaluation
        """
        test_variables = dict(test_variables) if test_variables else {}

        result = {
            'formula': formula,
            'test_variables': test_variables.copy(),
            'validation': self.validate_formula(formula),
            'evaluation_result': None,
            'evaluation_error': None
        }

        if result['validation']['valid']:
            try:
                result['evaluation_result'] = self.evaluate_formula(formula, test_variables)
            except FormulaError as e:
                result['evaluation_error'] = str(e)

        return result


# Global instance for easy importing
formula_builder = FormulaBuilder()

# Example usage and testing
if __name__ == "__main__":
    # Example formulas
    examples = [
        "capex * 0.20",  # 20% of capital expense
        "annual_savings * lifetime_years",  # Total lifetime savings
        "capex / annual_savings",  # Simple payback
        "min(capex * 0.30, 50000)",  # 30% of capex, capped at $50K
        "sqrt(peak_kw) * 1000",  # Square root of peak demand * 1000
        "capacity * 500 if capacity > 100 else capacity * 600",  # Conditional pricing
        "annual_kwh / 1000 * 0.05",  # 5 cents per MWh
        "max(sheddable_kw * 200, 5000)",  # Demand response value with minimum
    ]

    print("Formula Builder Testing")
    print("=" * 50)

    for formula in examples:
        print(f"\nTesting: {formula}")
        test_result = test_formula(formula)

        if test_result['validation']['valid']:
            print(f"✓ Valid formula")
            print(f"  Variables used: {test_result['validation']['variables_used']}")
            if test_result['evaluation_result'] is not None:
                print(f"  Test result: {test_result['evaluation_result']:,.2f}")
            else:
                print(f"  Evaluation error: {test_result['evaluation_error']}")
        else:
            print(f"✗ Invalid: {test_result['validation']['error']}")
