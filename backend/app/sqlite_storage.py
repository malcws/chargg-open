"""
SQLite Storage Adapter Implementation
Uses SQLAlchemy ORM for database operations
"""
import os
import json
from typing import List, Dict, Optional, Any
from datetime import datetime
from sqlalchemy import create_engine, Column, Integer, String, Float, Text, DateTime, JSON, text
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker, Session
from storage_adapter import StorageAdapter

Base = declarative_base()


class AnalysisRecord(Base):
    """
    SQLAlchemy model for analysis records.
    Maps to 'analysis_records' table.
    """
    __tablename__ = 'analysis_records'
    
    # Primary key
    id = Column(Integer, primary_key=True, autoincrement=True)
    
    # Client scoping for multi-tenant
    client_id = Column(String(50), nullable=False, default='default', index=True)
    
    # Facility information
    company_name = Column(String(255), nullable=False, index=True)
    address = Column(String(500))
    electric_utility = Column(String(255), index=True)
    rate_class = Column(String(255))
    annual_kwh = Column(Integer)
    peak_kw = Column(Float)
    sheddable_kw = Column(Float, default=0.0)
    gas_therms = Column(Float, default=0.0)  # ← ADD THIS
    gas_heating_pct = Column(Float, default=100.0)  # ← ADD THIS
    
    # Solution information
    solution_type = Column(String(255), nullable=False, index=True)
    
    # Economics
    baseline_bill = Column(Integer)
    initial_capex = Column(Integer)
    incentive_value = Column(Integer)
    capex = Column(Integer)  # After incentives
    annual_savings = Column(Integer)
    opex_annual = Column(Integer)
    broker_margin = Column(Integer)
    
    # Performance metrics
    payback_years = Column(Float)
    irr_percent = Column(Float)
    lifetime_years = Column(Integer)
    
    # Metadata
    sort_code = Column(String(50), index=True)
    user_id = Column(String(255), index=True)  # for user-tier filtering
    kwh_reduced = Column(Integer)  # for CO2 calculation in match-sorter
    analysis_timestamp = Column(DateTime, default=datetime.utcnow, index=True)
    
    # JSON fields for complex data
    applicable_incentives = Column(JSON)  # List of incentive names
    follow_up_answers = Column(JSON)  # Dictionary of Q&A
    capacity_override_inputs = Column(JSON)  # {solutionName: {key: value}} used for this run

    # Bill parsing provenance
    bill_parse_notes = Column(Text)
    solar_roof_kw = Column(Float)  # Roof scan ceiling passed to Solar formula
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert SQLAlchemy model to dictionary"""
        return {
            'id': self.id,
            'client_id': self.client_id,
            'company_name': self.company_name,
            'address': self.address,
            'electric_utility': self.electric_utility,
            'rate_class': self.rate_class,
            'annual_kwh': self.annual_kwh,
            'peak_kw': self.peak_kw,
            'sheddable_kw': self.sheddable_kw,
            'gas_therms': self.gas_therms,  # ← ADDED THIS LINE
            'gas_heating_pct': self.gas_heating_pct,  # ← ADDED THIS LINE
            'solution_type': self.solution_type,
            'baseline_bill': self.baseline_bill,
            'initial_capex': self.initial_capex,
            'incentive_value': self.incentive_value,
            'capex': self.capex,
            'annual_savings': self.annual_savings,
            'opex_annual': self.opex_annual,
            'broker_margin': self.broker_margin,
            'payback_years': self.payback_years,
            'irr_percent': self.irr_percent,
            'lifetime_years': self.lifetime_years,
            'sort_code': self.sort_code,
            'user_id': self.user_id,
            'kwh_reduced': self.kwh_reduced,
            'analysis_timestamp': self.analysis_timestamp.isoformat() if self.analysis_timestamp else None,
            'applicable_incentives': self.applicable_incentives,
            'follow_up_answers': self.follow_up_answers,
            'capacity_override_inputs': self.capacity_override_inputs,
            'bill_parse_notes': self.bill_parse_notes,
            'solar_roof_kw': self.solar_roof_kw
        }


class SQLiteStorageAdapter(StorageAdapter):
    """
    SQLite implementation of StorageAdapter.
    Uses file-based SQLite database for persistent storage.
    """
    
    def __init__(self, db_path: str = "data/energy_analysis.db"):
        """
        Initialize SQLite storage adapter.
        
        Args:
            db_path: Path to SQLite database file
        """
        # Ensure data directory exists
        os.makedirs(os.path.dirname(db_path) if os.path.dirname(db_path) else "data", exist_ok=True)
        
        # Create engine with connection pooling
        self.engine = create_engine(
            f'sqlite:///{db_path}',
            connect_args={'check_same_thread': False},  # Allow multi-threaded access
            echo=False  # Set to True for SQL query logging
        )
        
        # Create tables if they don't exist
        Base.metadata.create_all(self.engine)
        self._migrate_schema()  # Add any missing columns

        # Create session factory
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        
        print(f"✓ SQLite storage initialized: {db_path}")
    
    def _get_session(self) -> Session:
        """Create a new database session"""
        return self.SessionLocal()

    def save_analysis_records(
            self,
            records: List[Dict[str, Any]],
            client_id: Optional[str] = None
    ) -> int:
        """Save analysis records, overwriting existing records for the same
        facility+user and deleting any solutions no longer present."""
        session = self._get_session()

        try:
            effective_client_id = client_id or 'default'

            # Group incoming records by (company_name, address, user_id)
            # so we can handle orphan cleanup per facility+user combination.
            from collections import defaultdict
            facility_groups = defaultdict(list)
            for record in records:
                key = (
                    record.get('company_name'),
                    record.get('address'),
                    record.get('user_id')
                )
                facility_groups[key].append(record)

            for (company_name, address, user_id), group_records in facility_groups.items():
                incoming_solution_types = {r.get('solution_type') for r in group_records}

                # Step 1: Delete orphaned solutions — solutions that exist in the DB
                # for this facility+user but are NOT in the incoming set.
                orphan_query = session.query(AnalysisRecord).filter(
                    AnalysisRecord.client_id == effective_client_id,
                    AnalysisRecord.company_name == company_name,
                    AnalysisRecord.address == address,
                    AnalysisRecord.user_id == user_id,
                    ~AnalysisRecord.solution_type.in_(incoming_solution_types)
                )
                orphan_count = orphan_query.count()
                if orphan_count:
                    orphan_query.delete(synchronize_session=False)

                # Step 2: For each incoming record, delete the existing row (if any)
                # matching the full dedup key, then insert fresh.
                for record in group_records:
                    session.query(AnalysisRecord).filter(
                        AnalysisRecord.client_id == effective_client_id,
                        AnalysisRecord.company_name == company_name,
                        AnalysisRecord.address == address,
                        AnalysisRecord.user_id == user_id,
                        AnalysisRecord.solution_type == record.get('solution_type')
                    ).delete(synchronize_session=False)

                    db_record = AnalysisRecord(
                        client_id=effective_client_id,
                        company_name=record.get('company_name'),
                        address=record.get('address'),
                        electric_utility=record.get('electric_utility'),
                        rate_class=record.get('rate_class'),
                        annual_kwh=record.get('annual_kwh'),
                        peak_kw=record.get('peak_kw'),
                        sheddable_kw=record.get('sheddable_kw', 0.0),
                        gas_therms=record.get('gas_therms'),
                        gas_heating_pct=record.get('gas_heating_pct'),
                        solution_type=record.get('solution_type'),
                        baseline_bill=record.get('baseline_bill'),
                        initial_capex=record.get('initial_capex'),
                        incentive_value=record.get('incentive_value'),
                        capex=record.get('capex'),
                        annual_savings=record.get('annual_savings'),
                        opex_annual=record.get('opex_annual'),
                        broker_margin=record.get('broker_margin'),
                        payback_years=record.get('payback_years'),
                        irr_percent=record.get('irr_percent'),
                        lifetime_years=record.get('lifetime_years'),
                        sort_code=record.get('sort_code'),
                        user_id=user_id,
                        kwh_reduced=record.get('kwh_reduced'),
                        applicable_incentives=record.get('applicable_incentives'),
                        follow_up_answers=record.get('follow_up_answers'),
                        capacity_override_inputs=record.get('capacity_override_inputs'),
                        bill_parse_notes=record.get('bill_parse_notes'),
                        solar_roof_kw=record.get('solar_roof_kw'),
                        analysis_timestamp=datetime.fromisoformat(record['analysis_timestamp'])
                        if 'analysis_timestamp' in record
                        else datetime.utcnow()
                    )
                    session.add(db_record)

            session.commit()

            # Return total record count for this client (unchanged from before)
            total_count = session.query(AnalysisRecord).filter(
                AnalysisRecord.client_id == effective_client_id
            ).count()

            return total_count

        except Exception as e:
            session.rollback()
            raise Exception(f"Failed to save records to SQLite: {str(e)}")
        finally:
            session.close()
    
    def get_all_records(
        self, 
        client_id: Optional[str] = None,
        filters: Optional[Dict[str, Any]] = None
    ) -> List[Dict[str, Any]]:
        """Retrieve all records, optionally filtered"""
        session = self._get_session()
        
        try:
            effective_client_id = client_id or 'default'
            
            # Start with base query filtered by client
            query = session.query(AnalysisRecord).filter(
                AnalysisRecord.client_id == effective_client_id
            )
            
            # Apply additional filters if provided
            if filters:
                if 'sort_code' in filters:
                    query = query.filter(AnalysisRecord.sort_code == filters['sort_code'])
                if 'utility' in filters:
                    query = query.filter(AnalysisRecord.electric_utility == filters['utility'])
                if 'solution_type' in filters:
                    query = query.filter(AnalysisRecord.solution_type == filters['solution_type'])
                if 'company_name' in filters:
                    query = query.filter(AnalysisRecord.company_name.like(f"%{filters['company_name']}%"))
            
            # Order by most recent first
            query = query.order_by(AnalysisRecord.analysis_timestamp.desc())
            
            # Convert to dictionaries
            records = [record.to_dict() for record in query.all()]
            
            return records
            
        finally:
            session.close()
    
    def get_record_count(self, client_id: Optional[str] = None) -> int:
        """Get total number of records"""
        session = self._get_session()
        
        try:
            effective_client_id = client_id or 'default'
            
            count = session.query(AnalysisRecord).filter(
                AnalysisRecord.client_id == effective_client_id
            ).count()
            
            return count
            
        finally:
            session.close()
    
    def delete_records(
        self, 
        record_ids: List[int],
        client_id: Optional[str] = None
    ) -> int:
        """Delete specific records by ID"""
        session = self._get_session()
        
        try:
            effective_client_id = client_id or 'default'
            
            # Delete records matching IDs and client_id (security)
            deleted = session.query(AnalysisRecord).filter(
                AnalysisRecord.id.in_(record_ids),
                AnalysisRecord.client_id == effective_client_id
            ).delete(synchronize_session=False)
            
            session.commit()
            
            return deleted
            
        except Exception as e:
            session.rollback()
            raise Exception(f"Failed to delete records: {str(e)}")
        finally:
            session.close()
    
    def get_unique_sort_codes(self, client_id: Optional[str] = None) -> List[str]:
        """Get list of unique sort codes"""
        session = self._get_session()
        
        try:
            effective_client_id = client_id or 'default'
            
            # Query distinct sort codes, excluding empty/null
            sort_codes = session.query(AnalysisRecord.sort_code).filter(
                AnalysisRecord.client_id == effective_client_id,
                AnalysisRecord.sort_code.isnot(None),
                AnalysisRecord.sort_code != ''
            ).distinct().all()
            
            # Extract from tuples and sort
            codes = sorted([code[0] for code in sort_codes])
            
            return codes
            
        finally:
            session.close()

    """
    ADD THIS METHOD TO sqlite_storage.py (SQLiteStorageAdapter class)
    Add after the existing methods, before the health_check method.
    """

    def execute_query(
            self,
            query: str,
            params: tuple = (),
            fetch_one: bool = False,
            fetch_all: bool = False
    ):
        """
        Execute a raw SQL query (useful for custom tables like lead_events).

        Args:
            query: SQL query string
            params: Query parameters (tuple)
            fetch_one: Return single result
            fetch_all: Return all results

        Returns:
            Result of query (if fetching), None otherwise
        """
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(query, params)

            if fetch_one:
                result = cursor.fetchone()
                conn.commit()
                return result
            elif fetch_all:
                result = cursor.fetchall()
                conn.commit()
                return result
            else:
                conn.commit()
                return None
        except Exception as e:
            conn.rollback()
            raise e

    def health_check(self) -> bool:
        """Check if database is accessible"""
        try:
            session = self._get_session()
            session.execute(text("SELECT 1"))
            session.close()
            return True
        except Exception as e:
            print(f"❌ SQLite health check failed: {str(e)}")
            return False

    def _migrate_schema(self) -> None:
        """Add any missing columns to existing tables (safe to run on every startup)"""
        migrations = [
            "ALTER TABLE analysis_records ADD COLUMN user_id TEXT",
            "ALTER TABLE analysis_records ADD COLUMN kwh_reduced INTEGER",
            "ALTER TABLE analysis_records ADD COLUMN gas_therms REAL DEFAULT 0.0",
            "ALTER TABLE analysis_records ADD COLUMN gas_heating_pct REAL DEFAULT 100.0",
            "ALTER TABLE analysis_records ADD COLUMN bill_parse_notes TEXT",
            "ALTER TABLE analysis_records ADD COLUMN capacity_override_inputs TEXT",
            "ALTER TABLE analysis_records ADD COLUMN solar_roof_kw REAL",
        ]

        with self.engine.connect() as conn:
            for sql in migrations:
                try:
                    conn.execute(text(sql))
                    conn.commit()
                    print(f"✓ Migration applied: {sql}")
                except Exception:
                    # Column already exists - safe to ignore
                    pass
