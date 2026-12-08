import os
import httpx
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks
from sqlalchemy.orm import Session
from typing import List

from ..db.session import get_db
from ..models import config as config_models
from ..models import user as user_model
from ..models.project import ProjectUser
from ..schemas import config as config_schema
from .users import get_current_user
from datetime import datetime

QWEN_RETRIEVER_BASE_URL = os.getenv("QWEN_RETRIEVER_BASE_URL", "http://neuron.uiyunkim.com:8001")

router = APIRouter()

def check_project_access(project_id: int, user_id: int, db: Session):
    is_member = db.query(ProjectUser).filter(ProjectUser.project_id == project_id, ProjectUser.user_id == user_id).first()
    if not is_member:
        raise HTTPException(status_code=403, detail="Not a member of this project")

# --- Model Config Endpoints ---

@router.post("/model", response_model=config_schema.ModelConfigResponse)
def create_model_config(
    config: config_schema.ModelConfigCreate, 
    current_user: user_model.User = Depends(get_current_user), 
    db: Session = Depends(get_db)):
    
    check_project_access(config.project_id, current_user.id, db)
    new_config = config_models.ModelConfig(**config.dict(), owner_id=current_user.id)
    db.add(new_config)
    db.commit()
    db.refresh(new_config)
    return new_config

@router.get("/model", response_model=List[config_schema.ModelConfigResponse])
def get_model_configs(
    project_id: int,
    current_user: user_model.User = Depends(get_current_user), 
    db: Session = Depends(get_db)):
    
    check_project_access(project_id, current_user.id, db)
    return db.query(config_models.ModelConfig).filter(config_models.ModelConfig.project_id == project_id).all()

@router.put("/model/{config_id}", response_model=config_schema.ModelConfigResponse)
def update_model_config(
    config_id: int, 
    config: config_schema.ModelConfigCreate, 
    current_user: user_model.User = Depends(get_current_user), 
    db: Session = Depends(get_db)):
    
    db_config = db.query(config_models.ModelConfig).filter(config_models.ModelConfig.id == config_id).first()
    if not db_config:
        raise HTTPException(status_code=404, detail="Model config not found")
        
    check_project_access(db_config.project_id, current_user.id, db)
    check_project_access(config.project_id, current_user.id, db)
        
    for key, value in config.dict().items():
        setattr(db_config, key, value)
        
    db.commit()
    db.refresh(db_config)
    return db_config

@router.delete("/model/{config_id}")
def delete_model_config(
    config_id: int, 
    current_user: user_model.User = Depends(get_current_user), 
    db: Session = Depends(get_db)):
    
    config = db.query(config_models.ModelConfig).filter(config_models.ModelConfig.id == config_id).first()
    if not config:
        raise HTTPException(status_code=404, detail="Model config not found")
        
    check_project_access(config.project_id, current_user.id, db)
    db.delete(config)
    db.commit()
    return {"message": "Deleted"}

# --- Analysis Config Endpoints ---

@router.post("/analysis", response_model=config_schema.AnalysisConfigResponse)
def create_analysis_config(
    config: config_schema.AnalysisConfigCreate, 
    current_user: user_model.User = Depends(get_current_user), 
    db: Session = Depends(get_db)):
    
    check_project_access(config.project_id, current_user.id, db)
    new_config = config_models.AnalysisConfig(**config.dict(), owner_id=current_user.id)
    db.add(new_config)
    db.commit()
    db.refresh(new_config)
    return new_config

@router.get("/analysis", response_model=List[config_schema.AnalysisConfigResponse])
def get_analysis_configs(
    project_id: int,
    current_user: user_model.User = Depends(get_current_user), 
    db: Session = Depends(get_db)):
    
    check_project_access(project_id, current_user.id, db)
    return db.query(config_models.AnalysisConfig).filter(config_models.AnalysisConfig.project_id == project_id).all()

@router.put("/analysis/{config_id}", response_model=config_schema.AnalysisConfigResponse)
def update_analysis_config(
    config_id: int, 
    config: config_schema.AnalysisConfigCreate, 
    current_user: user_model.User = Depends(get_current_user), 
    db: Session = Depends(get_db)):
    
    db_config = db.query(config_models.AnalysisConfig).filter(config_models.AnalysisConfig.id == config_id).first()
    if not db_config:
        raise HTTPException(status_code=404, detail="Analysis config not found")
        
    check_project_access(db_config.project_id, current_user.id, db)
    check_project_access(config.project_id, current_user.id, db)
        
    for key, value in config.dict().items():
        setattr(db_config, key, value)
        
    db.commit()
    db.refresh(db_config)
    return db_config

@router.delete("/analysis/{config_id}")
def delete_analysis_config(
    config_id: int, 
    current_user: user_model.User = Depends(get_current_user), 
    db: Session = Depends(get_db)):
    
    config = db.query(config_models.AnalysisConfig).filter(config_models.AnalysisConfig.id == config_id).first()
    if not config:
        raise HTTPException(status_code=404, detail="Analysis config not found")
        
    check_project_access(config.project_id, current_user.id, db)
    db.delete(config)
    db.commit()
    return {"message": "Deleted"}

# --- Dataset Config Endpoints ---

@router.post("/datasets", response_model=config_schema.DatasetConfigResponse)
def create_dataset_config(
    config: config_schema.DatasetConfigCreate, 
    current_user: user_model.User = Depends(get_current_user), 
    db: Session = Depends(get_db)):
    
    check_project_access(config.project_id, current_user.id, db)
    # A dataset is just a saved query. Abstracts are fetched live from the
    # PubMed mirror when an analysis job runs, so nothing is pre-downloaded.
    new_config = config_models.DatasetConfig(**config.dict(), owner_id=current_user.id)
    db.add(new_config)
    db.commit()
    db.refresh(new_config)
    return new_config

@router.get("/datasets", response_model=List[config_schema.DatasetConfigResponse])
def get_dataset_configs(
    project_id: int,
    current_user: user_model.User = Depends(get_current_user), 
    db: Session = Depends(get_db)):
    
    check_project_access(project_id, current_user.id, db)
    return db.query(config_models.DatasetConfig).filter(config_models.DatasetConfig.project_id == project_id).all()

@router.put("/datasets/{config_id}", response_model=config_schema.DatasetConfigResponse)
def update_dataset_config(
    config_id: int, 
    config: config_schema.DatasetConfigCreate, 
    current_user: user_model.User = Depends(get_current_user), 
    db: Session = Depends(get_db)):
    
    db_config = db.query(config_models.DatasetConfig).filter(config_models.DatasetConfig.id == config_id).first()
    if not db_config:
        raise HTTPException(status_code=404, detail="Dataset config not found")
        
    check_project_access(db_config.project_id, current_user.id, db)
    check_project_access(config.project_id, current_user.id, db)
        
    for key, value in config.dict().items():
        setattr(db_config, key, value)

    db.commit()
    db.refresh(db_config)
    return db_config

@router.delete("/datasets/{config_id}")
def delete_dataset_config(
    config_id: int, 
    current_user: user_model.User = Depends(get_current_user), 
    db: Session = Depends(get_db)):
    
    config = db.query(config_models.DatasetConfig).filter(config_models.DatasetConfig.id == config_id).first()
    if not config:
        raise HTTPException(status_code=404, detail="Dataset config not found")
        
    check_project_access(config.project_id, current_user.id, db)
        
    # Invalidate the cached query -> PMID list so a re-created dataset re-runs the search
    from ..models.config import QueryCache
    if config.query:
        db.query(QueryCache).filter(QueryCache.query_term == config.query).delete()
    
    db.delete(config)
    db.commit()
    return {"message": "Deleted"}

@router.post("/datasets/{config_id}/refresh-cache")
def refresh_dataset_cache(
    config_id: int,
    current_user: user_model.User = Depends(get_current_user),
    db: Session = Depends(get_db)):
    """Drop the cached query -> PMID list for this dataset so the next analysis
    job re-runs the search (e.g. after a retriever index update or a changed
    retrieval limit). Abstracts always come live from the PubMed mirror, so
    this PMID list is the only cache a dataset has."""
    config = db.query(config_models.DatasetConfig).filter(config_models.DatasetConfig.id == config_id).first()
    if not config:
        raise HTTPException(status_code=404, detail="Dataset config not found")

    check_project_access(config.project_id, current_user.id, db)

    from ..models.config import QueryCache
    deleted = 0
    if config.query:
        deleted = db.query(QueryCache).filter(QueryCache.query_term == config.query).delete()
    db.commit()
    return {"message": "Query cache cleared", "cleared": bool(deleted)}


# --- Qwen Retriever proxy ---

@router.get("/qwen-models")
def get_qwen_models(current_user: user_model.User = Depends(get_current_user)):
    """Proxy GET {QWEN_RETRIEVER_BASE_URL}/api/models and return only ready models."""
    try:
        resp = httpx.get(f"{QWEN_RETRIEVER_BASE_URL}/api/models", timeout=5.0)
        resp.raise_for_status()
        models = resp.json()
        return [m for m in models if m.get("status") == "ready"]
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Qwen Retriever unavailable: {e}")

