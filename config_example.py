"""Sample candidate profile used when config.py is absent (fresh clone, tests).

Copy to config.py and replace with your own *verified* facts. Drafts may only use numbers and claims
that appear here or in profile.yaml; anything else is flagged as unsupported. config.py is git-ignored.
"""

CANDIDATE_PROFILE = {
    "name": "Aisha Noor Khan",
    "email": "you@example.com",
    "phone": "+00 000 0000000",
    "location": "Lahore, Pakistan",
    "timezone": "UTC+5",
    "target_roles": ["Machine Learning Engineer", "AI Engineer", "Data Scientist"],
    "education": [
        {"degree": "MS Computer Science", "institution": "Your University", "period": "2022 – 2024",
         "gpa": "", "details": "One line about your thesis or focus."},
    ],
    "verified_experience": [
        {
            "company": "Example AI Co",
            "role": "Machine Learning Engineer",
            "period": "2022 – Present",
            "domain": "Document AI",
            "highlights": [
                "Reduced Docker images from 70GB to 4.8GB for faster GPU deployments.",
                "Cut cloud spend by $4,000/month by right-sizing inference servers.",
                "Consolidated microservices from 130 to 100 with shared model serving.",
            ],
        },
    ],
    "technical_skills": {
        "Languages": ["Python", "SQL"],
        "ML/DL Frameworks": ["PyTorch", "TensorFlow"],
        "Models & Architectures": ["Transformers", "CNNs"],
        "MLOps & Deployment": ["Docker", "FastAPI", "MLflow"],
        "Domain Specialization": ["Computer Vision", "LLMs"],
    },
    "certifications": [],
    "pod_pitch_option": {"enabled": False, "description": ""},
}
